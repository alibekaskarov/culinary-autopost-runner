"""MCP-сервер автопостинга в Instagram: официальный Instagram API с Instagram Login. stdlib + Pillow.

python server.py            MCP по stdio (для Claude)
python server.py publish    выложить всё, чему пришло время (Планировщик Windows)
python server.py publish-cloud  то же из очереди в GitHub (запускает GitHub Actions)
"""
import base64, contextlib, csv, glob, hashlib, io, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPH = 'https://graph.instagram.com/v23.0/'  # токен входа через Instagram
FB = 'https://graph.facebook.com/v23.0/'  # токен Facebook/Единого входа/системного пользователя (начинается с EAA)
HOME = Path(os.environ.get('AUTOPOST_HOME') or Path.home() / '.culinary-autopost')  # вне OneDrive: тут токен
LOOKAHEAD = 3 * 86400  # ближайший пост дальше этого: не ждём, разбудит cron
LATE = timedelta(hours=6)  # просроченное сильнее не выкладываем пачкой, а помечаем missed
VIDEO = ('.mp4', '.mov')


def http(url, data=None, headers=None, method=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers or {}, method=method), timeout=300) as r:
            return json.loads(r.read() or b'{}')  # GitHub dispatch отвечает пустым 204
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'Meta {e.code}: {e.read().decode(errors="replace")[:500]}') from None


def api(path, token, post=False, base=GRAPH, **params):
    body = urllib.parse.urlencode({**params, 'access_token': token})
    return http(base + path, body.encode()) if post else http(f'{base}{path}?{body}')


def token_files():
    """По файлу на аккаунт: tokens/любое_имя.txt с токеном из кабинета Meta."""
    return sorted((HOME / 'tokens').glob('*.txt'))


def accounts():
    """({username: {ig, token}}, [ошибки по файлам]). Один битый токен не останавливает остальные."""
    good, bad = {}, []
    for f in token_files():
        token = f.read_text(encoding='utf-8-sig').strip()
        try:
            if token.startswith('EAA'):  # один такой токен открывает все Instagram, привязанные к его страницам
                pages = api('me/accounts', token, base=FB, fields='instagram_business_account{id,username}')['data']
                found = [p['instagram_business_account'] for p in pages if 'instagram_business_account' in p]
                for a in api('me/assigned_instagram_accounts', token, base=FB)['data']:  # токен «Единого входа»: Instagram напрямую
                    found.append(api(a['id'], token, base=FB, fields='id,username'))
                if not found:
                    raise RuntimeError('к токену не привязан ни один Instagram')
                for a in found:
                    good[a['username']] = {'ig': a['id'], 'token': token, 'base': FB}  # 1 токен = 1+ аккаунтов
            else:
                me = api('me', token, fields='user_id,username')
                good[me['username']] = {'ig': me['user_id'], 'token': token, 'base': GRAPH}
        except RuntimeError as e:
            bad.append(f'{f.name}: {e}')
    if not good and not bad:
        raise RuntimeError(f"Нет токенов: положите их в {HOME / 'tokens'} (см. README.md)")
    return good, bad


def refresh_tokens():
    """Токен живёт 60 дней: продлеваем раз в неделю, при неудаче повторим в следующий запуск."""
    for f in token_files():
        if time.time() - f.stat().st_mtime > 7 * 86400 and not f.read_text(encoding='utf-8-sig').startswith('EAA'):
            with contextlib.suppress(RuntimeError, OSError, KeyError):
                q = urllib.parse.urlencode({'grant_type': 'ig_refresh_token',
                                            'access_token': f.read_text(encoding='utf-8-sig').strip()})
                new = http('https://graph.instagram.com/refresh_access_token?' + q)['access_token']
                f.write_text(new, encoding='utf-8')


@contextlib.contextmanager
def queue():
    """Очередь под замком: планировщик и Claude не должны писать одновременно."""
    HOME.mkdir(parents=True, exist_ok=True)
    lock = HOME / 'lock'
    for _ in range(600):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            with contextlib.suppress(FileNotFoundError):
                if time.time() - lock.stat().st_mtime > 3600:  # остался после падения
                    lock.unlink()
            time.sleep(1)
    else:
        raise RuntimeError('Очередь занята, повторите позже')
    try:
        f = HOME / 'queue.json'
        q = json.loads(f.read_text(encoding='utf-8')) if f.exists() else []

        def save():
            tmp = HOME / 'queue.tmp'
            tmp.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding='utf-8')
            tmp.replace(f)

        yield q, save
        save()
    finally:
        lock.unlink(missing_ok=True)


def new_post(q, account, when, caption, files, kind='feed'):
    at = datetime.fromisoformat(when)
    if not at.tzinfo:
        raise ValueError('Укажите часовой пояс, например 2026-12-14T18:00+03:00')
    files = [str(Path(f).resolve()) for f in files]
    if not 1 <= len(files) <= 10:
        raise ValueError('Нужно от 1 до 10 файлов')
    for f in files:
        if not Path(f).is_file():
            raise ValueError(f'Нет файла {f}')
    if kind not in ('feed', 'story') or (kind == 'story' and len(files) != 1):
        raise ValueError('kind: feed или story (в сторис один файл)')
    if len(files) > 1 and any(f.lower().endswith(VIDEO) for f in files):
        raise ValueError('Видео поддерживается только одиночным Reels')
    if len(caption) > 2200 or caption.count('#') > 30:
        raise ValueError('Подпись: максимум 2200 знаков и 30 хэштегов')
    account = account.lstrip('@')
    for p in q:
        if (p['account'], p['at'], p['files'], p.get('kind', 'feed')) == (account, at.isoformat(), files, kind):
            return None  # повторный импорт плана не создаёт дублей
    q.append({'id': uuid.uuid4().hex[:8], 'account': account, 'at': at.isoformat(),
              'caption': caption, 'files': files, 'kind': kind, 'status': 'draft'})
    return q[-1]['id']


def jpeg(path):
    from PIL import Image
    buf = io.BytesIO()
    im = Image.open(path).convert('RGB')
    im.thumbnail((1440, 1800))
    im.save(buf, 'JPEG', quality=92)
    return buf.getvalue()


def auto_cover(video):
    """Обложка Reels: jpg рядом с видео под тем же именем, иначе кадр на 1-й секунде через ffmpeg, иначе None."""
    side = Path(video).with_suffix('.jpg')
    if side.exists():
        return str(side)
    out = HOME / 'covers' / f'{side.stem}.jpg'
    if out.exists():
        return str(out)
    ff = shutil.which('ffmpeg')
    if ff:
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([ff, '-y', '-ss', '1', '-i', video, '-frames:v', '1', '-q:v', '2', str(out)],
                       capture_output=True, timeout=120)
        if out.exists():
            return str(out)
    return None  # Instagram возьмёт кадр сам (thumb_offset)


def cloudinary(kind, action, params, data=None):
    """Подписанный запрос к Cloudinary: Instagram берёт файлы только по публичной ссылке."""
    f = HOME / 'cloudinary.txt'
    if not f.exists():
        raise RuntimeError(f'Нет ключа Cloudinary: положите CLOUDINARY_URL в {f} (см. README.md)')
    u = urllib.parse.urlsplit(f.read_text(encoding='utf-8-sig').strip().removeprefix('CLOUDINARY_URL='))
    params = {**params, 'timestamp': int(time.time())}
    sign = '&'.join(f'{k}={v}' for k, v in sorted(params.items())) + u.password
    params |= {'api_key': u.username, 'signature': hashlib.sha1(sign.encode()).hexdigest()}
    b = uuid.uuid4().hex
    body = ''.join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                   for k, v in params.items()).encode()
    if data:
        body += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="f"\r\n'
                 'Content-Type: application/octet-stream\r\n\r\n').encode() + data + b'\r\n'
    return http(f'https://api.cloudinary.com/v1_1/{u.hostname}/{kind}/{action}', body + f'--{b}--\r\n'.encode(),
                {'Content-Type': f'multipart/form-data; boundary={b}'})


def upload(path, uploaded):
    if path.startswith('http'):  # из облачной очереди: файл уже в Cloudinary
        return path
    video = path.lower().endswith(VIDEO)
    kind = 'video' if video else 'image'
    r = cloudinary(kind, 'upload', {}, Path(path).read_bytes() if video else jpeg(path))
    uploaded.append((kind, r['public_id']))
    return r['secure_url']


def ready(acc, container):
    for _ in range(100):
        s = api(container, acc['token'], base=acc['base'], fields='status_code,status')
        if s['status_code'] == 'FINISHED':
            return container
        if s['status_code'] in ('ERROR', 'EXPIRED'):
            raise RuntimeError(f"Instagram не принял файл: {s.get('status')}")
        time.sleep(3)
    raise RuntimeError('Instagram обрабатывает файл дольше 5 минут')


def publish(acc, post):
    t, media, b = acc['token'], f"{acc['ig']}/media", acc['base']
    files, uploaded = post['files'], []
    try:
        if post.get('kind') == 'story':
            key = 'video_url' if files[0].lower().endswith(VIDEO) else 'image_url'
            c = api(media, t, True, b, media_type='STORIES', **{key: upload(files[0], uploaded)})
        elif files[0].lower().endswith(VIDEO):
            cover = post.get('cover') or (None if files[0].startswith('http') else auto_cover(files[0]))
            extra = {'cover_url': upload(cover, uploaded)} if cover else {'thumb_offset': 1000}
            c = api(media, t, True, b, media_type='REELS', video_url=upload(files[0], uploaded), caption=post['caption'], **extra)
        elif len(files) == 1:
            c = api(media, t, True, b, image_url=upload(files[0], uploaded), caption=post['caption'])
        else:
            kids = [ready(acc, api(media, t, True, b, image_url=upload(f, uploaded), is_carousel_item='true')['id'])
                    for f in files]
            c = api(media, t, True, b, media_type='CAROUSEL', children=','.join(kids), caption=post['caption'])
        ready(acc, c['id'])
        return api(f"{acc['ig']}/media_publish", t, True, b, creation_id=c['id'])['id']
    finally:  # сбой уборки не должен превращать опубликованный пост в error
        for kind, public_id in uploaded:
            with contextlib.suppress(Exception):
                cloudinary(kind, 'destroy', {'public_id': public_id})


def publish_due(now=None):
    now = now or datetime.now(timezone.utc)
    done = []
    with queue() as (q, save):
        refresh_tokens()
        due = sorted((p for p in q if p['status'] == 'approved' and datetime.fromisoformat(p['at']) <= now),
                     key=lambda p: datetime.fromisoformat(p['at']))
        accs = accounts()[0] if due else {}
        for p in due:
            if now - datetime.fromisoformat(p['at']) > LATE:
                p['status'] = 'missed'
            else:
                p['status'] = 'publishing'  # если процесс умрёт, повторно само не выложится
                save()
                try:
                    if p['account'] not in accs:
                        raise RuntimeError(f"@{p['account']} не подключён: проверьте токен (list_accounts)")
                    p['media_id'], p['status'] = publish(accs[p['account']], p), 'done'
                    p.pop('error', None)
                except Exception as e:
                    p['status'], p['error'] = 'error', str(e)
            done.append({k: p.get(k) for k in ('id', 'account', 'status', 'error')})
            save()
    return done


# ---------- облако: очередь queue.json в приватном репозитории GitHub, публикует GitHub Actions ----------
def gh(method='GET', data=None, path=None):
    """github.txt: строка 1 - owner/repo с очередью, строка 2 - токен (в Actions - AUTOPOST_REPO/AUTOPOST_PAT)."""
    repo, token = os.environ.get('AUTOPOST_REPO'), os.environ.get('AUTOPOST_PAT')
    if not (repo and token):
        repo, token = (HOME / 'github.txt').read_text(encoding='utf-8-sig').split()
    path = path or f'{repo}/contents/queue.json'
    for attempt in range(5):  # 5xx и обрывы у GitHub бывают раз в сутки: запрос безопасно повторить (PUT с sha даст 409, а не дубль)
        try:
            return http(f'https://api.github.com/repos/{path}', data and json.dumps(data).encode(),
                        {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'}, method)
        except (RuntimeError, OSError) as e:
            if attempt == 4 or not (isinstance(e, OSError) or str(e).startswith('Meta 5')):
                raise
            time.sleep(2 ** attempt * 3)


def dispatch():
    """Запустить публикатор сейчас: расписание GitHub срабатывает раз в несколько часов."""
    repo = os.environ.get('AUTOPOST_REPO') or (HOME / 'github.txt').read_text(encoding='utf-8-sig').split()[0]
    gh('POST', {'ref': 'main'}, f"{repo.split('/')[0]}/culinary-autopost-runner/actions/workflows/autopost.yml/dispatches")


def cloud_read():
    f = gh()
    return f, json.loads(base64.b64decode(f['content']) or b'[]')


def cloud_update(change):
    """Прочитать очередь, применить change(q), записать; если за это время её изменил другой - повторить."""
    for _ in range(5):
        f, q = cloud_read()
        out = change(q)
        body = base64.b64encode(json.dumps(q, ensure_ascii=False, indent=1).encode()).decode()
        try:
            gh('PUT', {'message': 'queue', 'sha': f['sha'], 'content': body})
            return out
        except RuntimeError as e:
            if '409' not in str(e) and '422' not in str(e):
                raise
    raise RuntimeError('Очередь в GitHub занята, повторите')


def cloud(action, **data):
    if action == 'list':
        return {'posts': [{k: p.get(k) for k in ('id', 'status', 'error')} for p in cloud_read()[1]]}

    def change(q):
        if action == 'add':
            for p in data['posts']:
                if not any(x['id'] == p['id'] and x['status'] in ('done', 'publishing') for x in q):
                    q[:] = [x for x in q if x['id'] != p['id']] + [p]
        else:  # cancel: уже выходящий или вышедший не отменить
            hit = [x for x in q if x['id'] in data['ids'] and x['status'] not in ('done', 'publishing')]
            for x in hit:
                x['status'] = 'cancelled'
            return {'cancelled': [x['id'] for x in hit]}
    return cloud_update(change) or {}


def use_cloud():
    return (HOME / 'github.txt').exists()


def send_to_cloud(posts):
    uploaded, out = [], []
    try:
        for p in posts:
            first = len(uploaded)
            post = {**{k: p[k] for k in ('id', 'account', 'at', 'caption')}, 'kind': p.get('kind', 'feed')}
            post['files'] = [upload(f, uploaded) for f in p['files']]
            if p['files'][0].lower().endswith(VIDEO) and post['kind'] != 'story':
                cover = auto_cover(p['files'][0])
                if cover:
                    post['cover'] = upload(cover, uploaded)
            out.append({**post, 'status': 'approved', 'cloud_ids': uploaded[first:]})
        cloud('add', posts=out)
    except Exception:
        for kind, pid in uploaded:
            with contextlib.suppress(Exception):
                cloudinary(kind, 'destroy', {'public_id': pid})
        raise
    with contextlib.suppress(Exception):  # пост уже в очереди, cron подстрахует
        dispatch()


def publish_cloud():
    """Запуск в GitHub Actions: очередь из репозитория -> публикация -> статусы обратно, временные файлы убрать."""
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / 'tokens').mkdir(exist_ok=True)
    for name, token in json.loads(os.environ['AUTOPOST_TOKENS']).items():
        (HOME / 'tokens' / f'{name}.txt').write_text(token, encoding='utf-8')
    (HOME / 'cloudinary.txt').write_text(os.environ['CLOUDINARY_URL'], encoding='utf-8')
    (HOME / 'queue.json').write_text(json.dumps(cloud_read()[1], ensure_ascii=False), encoding='utf-8')
    done = publish_due()
    ids = {d['id'] for d in done}
    mine = {p['id']: p for p in json.loads((HOME / 'queue.json').read_text(encoding='utf-8')) if p['id'] in ids}

    def change(q):
        for p in q:  # реальность важнее: вышедший пост отменой не стереть
            if p['id'] in mine:
                p.update({k: mine[p['id']].get(k) for k in ('status', 'media_id', 'error')})
    if mine:
        cloud_update(change)
        for p in mine.values():
            for kind, pid in p.get('cloud_ids', []):
                with contextlib.suppress(Exception):
                    cloudinary(kind, 'destroy', {'public_id': pid})
    return done


def watch_cloud(seconds=5.5 * 3600):
    """Один запуск Actions: ждать ближайший пост и публиковать вовремя; не успел - передать эстафету следующему."""
    deadline, done = time.monotonic() + seconds, []
    while True:
        done += publish_cloud()
        replying = reply_cloud()
        times = [datetime.fromisoformat(p['at']) for p in cloud_read()[1] if p['status'] == 'approved']
        wait = (min(times) - datetime.now(timezone.utc)).total_seconds() if times else None
        if (wait is None or wait > LOOKAHEAD) and not replying:
            return done
        pause = max(10, min(300 if wait is None else wait, 300))  # заодно раз в 5 минут смотрим комментарии и Direct
        failed = any(r['status'] in ('error', 'missed') for r in done)  # выйти сразу, чтобы письмо пришло сейчас
        if failed or time.monotonic() + pause > deadline:
            dispatch()
            return done
        time.sleep(pause)


# ---------- инструменты MCP ----------
def list_accounts():
    good, bad = accounts()
    return {'accounts': list(good), 'errors': bad}


def context_file(account):
    name = account.lstrip('@')
    if not name.replace('.', '').replace('_', '').isalnum():
        raise ValueError('Некорректное имя аккаунта')
    return HOME / 'context' / f'{name}.md'


def get_context(account):
    f = context_file(account)
    return f.read_text(encoding='utf-8') if f.exists() else 'Контекст пока не задан'


def set_context(account, text):
    f = context_file(account)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding='utf-8')
    return 'сохранено'


def add_post(account, at, caption, files, kind='feed'):
    with queue() as (q, _):
        return new_post(q, account, at, caption, files, kind) or 'такой пост уже есть'


def import_plan(account, csv_path, utc_offset):
    base = Path(csv_path).resolve().parent
    added, skipped = [], []
    with open(csv_path, encoding='utf-8-sig', newline='') as f, queue() as (q, _):
        for n, row in enumerate(csv.DictReader(f, delimiter=';'), 2):
            col = lambda *names: next((v.strip() for k, v in row.items() for s in names if k.startswith(s) and v), '')
            files = sorted(glob.glob(str(base / col('Файлы', 'Files')))) if col('Файлы', 'Files') else []
            try:
                text = '\n\n'.join(x for x in (col('Подпись', 'Caption'), col('Хэштеги', 'Hashtags')) if x)
                pid = new_post(q, account, f"{col('Дата', 'Date')}T{col('Время', 'Time')}{utc_offset}", text, files)
                if pid:
                    added.append({'id': pid, 'row': n, 'check': col('Проверить', 'Check')})
            except ValueError as e:
                skipped.append({'row': n, 'why': str(e)})
    return {'added': added, 'skipped': skipped}


def list_posts(account='', status=''):
    with queue() as (q, _):
        if use_cloud() and any(p['status'] == 'cloud' or p.get('cloud') for p in q):
            remote = {r['id']: r for r in cloud('list')['posts']}
            for p in q:
                r = remote.get(p['id'])
                if r and (p['status'] == 'cloud' or p.get('cloud')):
                    p['cloud'] = True
                    p['status'] = 'cloud' if r['status'] == 'approved' else r['status']
                    p['error'] = r['error']
        return sorted((p for p in q if (not account or p['account'] == account.lstrip('@'))
                       and (not status or p['status'] == status)), key=lambda p: datetime.fromisoformat(p['at']))


def set_status(ids, status):
    if status not in ('approved', 'draft', 'cancelled'):
        raise ValueError('status: approved | draft | cancelled')
    with queue() as (q, _):
        hit = [p for p in q if p['id'] in ids and p['status'] != 'done']
        sent = [p['id'] for p in hit if p['status'] == 'cloud']
        if status != 'approved' and sent:
            stopped = set(cloud('cancel', ids=sent)['cancelled'])
            hit = [p for p in hit if p['id'] not in sent or p['id'] in stopped]  # уже выходящий не отменить
        if status == 'approved' and use_cloud():
            hit = [p for p in hit if p['status'] != 'cloud']
            send_to_cloud(hit)
            for p in hit:
                p['cloud'] = True
        for p in hit:
            p['status'] = 'cloud' if status == 'approved' and use_cloud() else status
    return {'changed': [p['id'] for p in hit]}


# ---------- комментарии, автоответы, здоровье ----------
def acc_of(account):
    good, bad = accounts()
    name = account.lstrip('@')
    if name not in good:
        raise ValueError(f'@{name} не подключён: {good and list(good) or bad}')
    return good[name]


def list_comments(account, media_id='', limit=25):
    """Комментарии к посту (или к 5 последним постам). Без ответов на ваши же комментарии."""
    a = acc_of(account)
    f = f'id,comments.limit({limit}){{id,text,username,timestamp,replies{{id,username}}}}'  # одним запросом: бережём лимит Meta
    posts = [api(media_id, a['token'], base=a['base'], fields=f)] if media_id else \
        api(f"{a['ig']}/media", a['token'], base=a['base'], limit=5, fields=f)['data']
    out = []
    for m in posts:
        for c in m.get('comments', {}).get('data', []):
            out.append({'media': m['id'], 'id': c['id'], 'user': c.get('username'), 'text': c.get('text', ''),
                        'at': c.get('timestamp'), 'replied': any(r.get('username') == account.lstrip('@')
                                                                 for r in c.get('replies', {}).get('data', []))})
    return out


def reply_comment(account, comment_id, text):
    a = acc_of(account)
    return api(f'{comment_id}/replies', a['token'], True, a['base'], message=text)


def hide_comment(account, comment_id, hide=True):
    a = acc_of(account)
    return api(comment_id, a['token'], True, a['base'], hide='true' if hide else 'false')


def delete_comment(account, comment_id):
    a = acc_of(account)
    return http(f"{a['base']}{comment_id}?" + urllib.parse.urlencode({'access_token': a['token']}), method='DELETE')


def dm_comment(account, comment_id, text):
    """Личный ответ автору комментария (Private Reply): работает в течение 7 дней после комментария, один раз."""
    a = acc_of(account)
    return api(f"{a['ig']}/messages", a['token'], True, a['base'],
               recipient=json.dumps({'comment_id': comment_id}), message=json.dumps({'text': text}))


def matches(rule, text):
    """Ключ - начало слова; с пробелом в конце - слово целиком («обе », но не «обед»)."""
    return any(re.search(r'(?<!\w)' + re.escape(k.strip()) + (r'(?!\w)' if k.endswith(' ') else ''), text, re.I) for k in rule['keywords'])


def by_language(rules, text, field):
    """Сначала правила на языке собеседника (кириллица или нет); без букв ('+', смайлик) - порядок из rules.json."""
    cyr = lambda t: bool(re.search('[а-яё]', t, re.I))
    return sorted(rules, key=lambda r: cyr(r[field]) != cyr(text)) if re.search(r'[^\W\d_]', text) else rules


def fresh(stamp, hours):
    return datetime.now(timezone.utc) - datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%S%z') < timedelta(hours=hours)


NO = re.compile(r'(?<!\w)(не интерес|неинтерес|не нужно|не надо|не пишите|отпис|стоп|no thank|not interested|stop)', re.I)
BYE = re.compile(r'\W*(спасибо|благодарю|ок|окей|хорошо|понял|поняла|ok|okay|thanks|thank you)?( большое)?\W*', re.I)


def daytime():
    return 10 <= datetime.now(timezone(timedelta(hours=3))).hour < 21  # Стамбул


def subscribe():
    """Без подписки на messages Meta считает окно ответа закрытым (ошибка 10/2534022), даже если человек только что написал."""
    for a in accounts()[0].values():
        with contextlib.suppress(RuntimeError):  # нет права на сообщения: посты и комментарии работают и так
            api(f"{a['ig']}/subscribed_apps", a['token'], True, a['base'], subscribed_fields='messages')


def direct_answers(account, rules, waiting=None):
    """[(id собеседника, его текст, ответ)]. Правило без keywords - приветствие. Язык ответа - как у собеседника.
    Один и тот же ответ дважды не шлём; old - прежние тексты правила, чтобы бот узнавал свои старые сообщения;
    если за последние 7 дней в переписке ответил человек (текст не из правил) - бот молчит.
    followup правила: одно напоминание на переписку, если после ответа бота человек молчит 4 часа (днём, пока открыто окно Meta).
    waiting (список) пополняется id сообщений, на которые за 2 часа никто не ответил."""
    a = acc_of(account)
    norm = lambda t: ' '.join((t or '').split())  # Instagram может менять пробелы
    texts, out = [norm(t) for r in rules if r.get('direct') for t in [r['direct'], *r.get('old', [])]], []
    passed = [norm(r['direct']) for r in rules if r.get('fallback')]
    promised = passed + [norm(r['direct']) for r in rules if r.get('manager')]  # обещали ответить лично: клиент всё ещё ждёт
    nudges = [norm(r['followup']) for r in rules if r.get('followup')]
    if not texts:
        return out
    for conv in api(f"{a['ig']}/conversations", a['token'], base=a['base'], platform='instagram', limit=20,
                    fields='messages.limit(20){id,created_time,from,message}')['data']:
        msgs = conv.get('messages', {}).get('data', [])  # новые первыми
        ours = [m for m in msgs if m['from'].get('username') == account.lstrip('@')]
        own = [norm(m.get('message')) for m in ours]
        if not msgs:
            continue
        human = any(norm(m.get('message')) not in texts + nudges and fresh(m['created_time'], 7 * 24) for m in ours)
        if ours and msgs[0] is ours[0]:
            theirs = [m for m in msgs if m not in ours]
            if waiting is not None and own[0] in promised and theirs and fresh(theirs[0]['created_time'], 48):
                waiting.append(theirs[0]['id'])
            rule = next((r for r in rules if r.get('followup') and own[0] in [norm(t) for t in [r['direct'], *r.get('old', [])]]), None)
            if rule and theirs and not human and daytime() and fresh(theirs[0]['created_time'], 23) \
                    and not fresh(ours[0]['created_time'], 4) and not any(o in nudges for o in own) \
                    and not any(NO.search(m.get('message') or '') for m in theirs):
                out.append((theirs[0]['from']['id'], '', rule['followup']))
            continue
        last = msgs[0].get('message') or ''
        if waiting is not None and fresh(msgs[0]['created_time'], 48) and not fresh(msgs[0]['created_time'], 2) \
                and not (last and BYE.fullmatch(last)):
            waiting.append(msgs[0]['id'])
        if human or not fresh(msgs[0]['created_time'], 23):
            continue
        new = msgs[:msgs.index(ours[0])] if ours else msgs  # всё, что написали после нашего ответа
        text = '\n'.join(m.get('message') or '' for m in reversed(new))
        left = by_language([r for r in rules if r.get('direct') and norm(r['direct']) not in own], text, 'direct')
        hit = next((r for r in left if matches(r, text)), None) or next(
            (r for r in left if not r['keywords'] and bool(r.get('fallback')) == bool(own)), None)
        if hit and hit.get('fallback') and (NO.search(text) or (text and BYE.fullmatch(text)) or any(o in passed for o in own)):
            hit = None  # на «спасибо» и отказ не отвечаем, «передали менеджеру» говорим один раз
        if hit:
            out.append((msgs[0]['from']['id'], text, hit['direct']))
    return out


def auto_reply(account='', rules=None, waiting=None):
    """Комментарии и Direct по правилам HOME/rules.json (в облаке - rules.json в приватном репозитории), формат: examples/.
    Пока enabled не true - только показывает, на что ответил бы (сухой прогон). Комментарии старше 2 суток не трогаем."""
    f = HOME / 'rules.json'
    if rules is None:
        rules = json.loads(f.read_text(encoding='utf-8')) if f.exists() else {}
    live, done_f = bool(rules.get('enabled')), HOME / 'replied.json'
    done = set(json.loads(done_f.read_text(encoding='utf-8'))) if done_f.exists() else set()
    out = []

    def answer(row, send):
        """Сбой одного ответа (или нет права на Direct) не останавливает остальные."""
        try:
            if live:
                send()
            out.append({**row, 'sent': live})
        except (RuntimeError, OSError) as e:
            out.append({**row, 'sent': False, 'error': str(e)})

    for name, rs in rules.get('accounts', {}).items():
        if account and name != account.lstrip('@'):
            continue
        for c in list_comments(name):
            hit = next((r for r in by_language([r for r in rs if r.get('reply')], c['text'], 'reply') if matches(r, c['text'])), None)
            if not hit or c['replied'] or c['id'] in done or c['user'] == name or not fresh(c['at'], 48):
                continue

            def send():
                done.add(c['id'])  # до отправки: при обрыве связи лучше промолчать, чем ответить дважды
                HOME.mkdir(parents=True, exist_ok=True)
                done_f.write_text(json.dumps(sorted(done)), encoding='utf-8')
                reply_comment(name, c['id'], hit['reply'])
                if hit.get('dm'):  # воронка «напишите START»: публичный ответ + личное сообщение
                    with contextlib.suppress(RuntimeError):  # окно 7 дней/один раз: сбой DM не отменяет ответ
                        dm_comment(name, c['id'], hit['dm'])
            answer({'account': name, 'comment': c['id'], 'user': c['user'], 'text': c['text'],
                    'reply': hit['reply'], 'dm': hit.get('dm')}, send)
        try:
            ids = []
            chats = direct_answers(name, rs, ids)
            if waiting is not None:
                waiting += [(name, i) for i in ids]
        except (RuntimeError, OSError) as e:
            out.append({'account': name, 'direct': None, 'sent': False, 'error': str(e)})
            continue
        a = acc_of(name) if chats else None
        for user, text, reply in chats:
            answer({'account': name, 'direct': user, 'text': text, 'reply': reply}, lambda: api(
                f"{a['ig']}/messages", a['token'], True, a['base'], recipient=json.dumps({'id': user}),
                message=json.dumps({'text': reply})))
    return out


def alert_owner(repo, waiting):
    """Письмо владельцу (cloud/alert.yml в приватном репозитории), один раз на каждое сообщение. Без имён и текстов."""
    path = f'{repo}/contents/alerts.json'
    try:
        f = gh(path=path)
        seen = json.loads(base64.b64decode(f['content']))
    except RuntimeError as e:
        if '404' not in str(e):
            raise
        f, seen = {}, []
    new = [w for w in waiting if w[1] not in seen]
    if not new:
        return
    # сначала запись, потом письмо: лучше потерять одно письмо, чем слать его каждые 5 минут
    body = base64.b64encode(json.dumps((seen + [i for _, i in new])[-500:]).encode()).decode()
    gh('PUT', {'message': 'alerts', 'content': body, **({'sha': f['sha']} if f else {})}, path)
    names = [n for n, _ in new]
    text = 'Ждут ответа в Direct: ' + ', '.join(f'@{n} - {names.count(n)}' for n in dict.fromkeys(names))
    gh('POST', {'ref': 'main', 'inputs': {'text': text}}, f'{repo}/actions/workflows/alert.yml/dispatches')


def reply_cloud():
    """Ответы из облака. True - автоответы включены. Журнал Actions публичный: печатаем только счётчики, без текстов и имён."""
    try:
        repo = os.environ.get('AUTOPOST_REPO') or (HOME / 'github.txt').read_text(encoding='utf-8-sig').split()[0]
        try:
            rules = json.loads(base64.b64decode(gh(path=f'{repo}/contents/rules.json')['content']))
        except RuntimeError as e:
            if '404' in str(e):
                return False  # правил нет
            raise
        if not rules.get('enabled'):
            return False
        waiting = []
        res = auto_reply(rules=rules, waiting=waiting)
        if res:
            print('ответов:', sum(r['sent'] for r in res), 'ошибок:', sum('error' in r for r in res), flush=True)
        if waiting:
            alert_owner(repo, waiting)
    except Exception as e:  # ответы не должны ломать публикацию
        print('автоответы не сработали:', type(e).__name__, flush=True)
    return True


def health():
    """Всё ли готово к автопубликации: токены, лимит Instagram, очередь, ffmpeg, облако."""
    good, bad = accounts()
    out = {'accounts': {}, 'errors': bad, 'ffmpeg': bool(shutil.which('ffmpeg')), 'cloud': use_cloud(),
           'cloudinary': (HOME / 'cloudinary.txt').exists()}
    for name, a in good.items():
        used = api(f"{a['ig']}/content_publishing_limit", a['token'], base=a['base'])['data'][0]['quota_usage']
        out['accounts'][name] = {'type': 'facebook' if a['base'] == FB else 'instagram', 'posted_24h': f'{used}/100'}
    with queue() as (q, _):
        out['queue'] = {st: sum(p['status'] == st for p in q) for st in sorted({p['status'] for p in q})}
    return out


S = {'type': 'string'}
L = {'type': 'array', 'items': S}
TOOLS = {f.__name__: (f, doc, props, req) for f, doc, props, req in (
    (list_accounts, 'Подключённые Instagram-аккаунты', {}, []),
    (get_context, 'Контекст аккаунта (тон, правила, язык). Читай перед тем, как писать подписи.', {'account': S}, ['account']),
    (set_context, 'Записать контекст аккаунта целиком', {'account': S, 'text': S}, ['account', 'text']),
    (add_post, 'Добавить черновик: 1 фото, карусель до 10 или 1 видео (Reels); kind=story - сторис (1 файл, без подписи). at - ISO 8601 с поясом. Обложка Reels: jpg рядом с видео, иначе кадр через ffmpeg.',
     {'account': S, 'at': S, 'caption': S, 'files': L, 'kind': S}, ['account', 'at', 'caption', 'files']),
    (list_comments, 'Комментарии к посту или к 5 последним', {'account': S, 'media_id': S}, ['account']),
    (reply_comment, 'Ответить на комментарий. Только по просьбе пользователя или по его правилам.', {'account': S, 'comment_id': S, 'text': S}, ['account', 'comment_id', 'text']),
    (hide_comment, 'Скрыть комментарий (hide=false вернуть)', {'account': S, 'comment_id': S}, ['account', 'comment_id']),
    (delete_comment, 'Удалить комментарий (свой или под вашим постом)', {'account': S, 'comment_id': S}, ['account', 'comment_id']),
    (dm_comment, 'Личное сообщение автору комментария (один раз, до 7 дней)', {'account': S, 'comment_id': S, 'text': S}, ['account', 'comment_id', 'text']),
    (auto_reply, 'Автоответы по правилам rules.json (пока enabled не true - сухой прогон)', {'account': S}, []),
    (health, 'Проверка: токены, лимит, очередь, ffmpeg, облако', {}, []),
    (import_plan, 'Загрузить контент-план CSV (разделитель ;) в черновики. utc_offset вида +05:00.',
     {'account': S, 'csv_path': S, 'utc_offset': S}, ['account', 'csv_path', 'utc_offset']),
    (list_posts, 'Очередь постов и их статусы', {'account': S, 'status': S}, []),
    (set_status, 'approved (выложится по расписанию) / draft / cancelled. approved только после явного «ок» пользователя.',
     {'ids': L, 'status': S}, ['ids', 'status']),
    (publish_due, 'Выложить сейчас всё одобренное, чему пришло время', {}, []),
)}


def handle(msg):
    method, params = msg.get('method'), msg.get('params') or {}
    if method == 'initialize':
        return {'protocolVersion': params.get('protocolVersion', '2025-06-18'), 'capabilities': {'tools': {}},
                'serverInfo': {'name': 'autopost', 'version': '1.3'}}
    if method == 'tools/list':
        return {'tools': [{'name': n, 'description': d, 'inputSchema': {'type': 'object', 'properties': p, 'required': r}}
                          for n, (_, d, p, r) in TOOLS.items()]}
    if method == 'tools/call':
        try:
            out, err = TOOLS[params['name']][0](**params.get('arguments') or {}), False
        except Exception as e:
            out, err = f'{type(e).__name__}: {e}', True
        return {'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False)}], 'isError': err}
    return {}  # ping


if __name__ == '__main__':
    for stream in (sys.stdin, sys.stdout):
        if stream:  # под pythonw (Планировщик) консоли нет
            stream.reconfigure(encoding='utf-8')
    if sys.argv[1:] == ['publish-cloud']:
        result = watch_cloud()
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(any(r['status'] in ('error', 'missed') for r in result))  # красный запуск = письмо от GitHub
    if sys.argv[1:] == ['publish']:
        result = publish_due()
        if (HOME / 'rules.json').exists() and not use_cloud():  # с облаком отвечает оно, иначе будут дубли
            with contextlib.suppress(Exception):  # ответы не должны ломать публикацию
                result += [{'reply': r} for r in auto_reply() if r['sent']]
        if result:
            HOME.mkdir(parents=True, exist_ok=True)
            with open(HOME / 'log.txt', 'a', encoding='utf-8') as log:
                log.write(f'{datetime.now():%F %T} {json.dumps(result, ensure_ascii=False)}\n')
    else:
        for line in sys.stdin:
            msg = json.loads(line)
            if 'id' in msg:  # на уведомления не отвечаем
                print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': handle(msg)}, ensure_ascii=False), flush=True)

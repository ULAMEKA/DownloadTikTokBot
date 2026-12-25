"""Russian reports over anonymous analytics aggregates."""
import asyncio
import csv
import io
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from services import analytics, settings

TITLES = {'home': 'Обзор', 'audience': 'Аудитория', 'downloads': 'Загрузки', 'platforms': 'Платформы', 'features': 'Функции', 'errors': 'Ошибки', 'performance': 'Скорость', 'chart': 'Активность по часам UTC', 'inline': 'Inline'}
PLATFORM_NAMES = {**settings.PLATFORMS, **settings.RETIRED, 'telegram': 'Telegram', 'other': 'Другое'}
ENTRY_NAMES = {'link': 'Ссылка', 'inline': 'Inline', 'attachment': 'Вложение', 'command': 'Команда', 'private': 'Личный чат', 'group': 'Группа', 'other': 'Другое'}
MODE_NAMES = {'voice': 'Голосовое', 'video': 'Видео', 'photo': 'Фото', 'audio': 'MP3 / аудио', 'album': 'Альбом', 'recognition': 'Распознавание', 'video_note': 'Кружок', 'spoiler': 'Спойлер', 'no_description': 'Без описания', 'no_description_spoiler': 'Без описания и со спойлером', 'other': 'Другое'}
REASON_NAMES = {'auth': 'YouTube запросил вход', 'forbidden': 'Доступ запрещён (403)', 'network': 'Сбой сети или сервера', 'format': 'Нет выбранного качества', 'download': 'Ошибка загрузки', 'unavailable': 'Недоступно', 'unsupported': 'Не поддерживается', 'size': 'Превышен размер', 'timeout': 'Истекло время ожидания', 'delivery': 'Ошибка отправки', 'recognition': 'Ошибка распознавания', 'internal': 'Внутренняя ошибка', 'conversion': 'Ошибка обработки', 'rate_limit': 'Ограничение частоты', 'partial': 'Частичная обработка', 'other': 'Другая причина', '': 'Причина не указана'}


def _data(start, end):
    analytics._ensure_init()
    lo = (start or date.min).isoformat()
    hi = end.isoformat()
    with analytics._connect() as con:
        rows = con.execute('SELECT hour,event,platform,entry,mode,reason,count,elapsed_ms,size FROM aggregates WHERE substr(hour,1,10) BETWEEN ? AND ?', (lo, hi)).fetchall()
        audience = con.execute('''SELECT a.kind, COUNT(DISTINCT a.identifier), COUNT(DISTINCT CASE WHEN u.first_day BETWEEN ? AND ? THEN a.identifier END), COUNT(DISTINCT CASE WHEN u.first_day < ? THEN a.identifier END), COUNT(*) FROM active_days a JOIN audience u ON u.kind=a.kind AND u.identifier=a.identifier WHERE a.day BETWEEN ? AND ? GROUP BY a.kind''', (lo, hi, lo, lo, hi)).fetchall()
    return rows, {r[0]: r[1:] for r in audience}


def _sum(rows, event):
    return sum(r[6] for r in rows if r[1] == event)


def _bar(value, maximum):
    return '▰' * round(10 * value / maximum) if maximum else '—'


def _dimensions(rows, index, names):
    counts = Counter()
    for row in rows:
        if row[1] == 'request':
            counts[row[index]] += row[6]
    return [f'{names.get(name, "Другое")}: {count}' for name, count in counts.most_common()] or ['Нет данных']


def _audience_lines(audience):
    lines = []
    for key, label in [('user', 'Пользователи'), ('group', 'Группы')]:
        active, new, returning, _ = audience.get(key, (0, 0, 0, 0))
        lines.append(f'{label}: активных {active}, новых {new}, вернувшихся {returning}')
    return lines


def _error_lines(rows):
    lines = []
    for event, title in (("failure", "Итоговые ошибки"), ("retry", "Причины повторов")):
        counts = Counter()
        for row in rows:
            if row[1] == event:
                counts[row[5]] += row[6]
        if counts:
            lines.append(title)
            lines.extend(f'{REASON_NAMES.get(code, "Другая причина")}: {n}' for code, n in counts.most_common())
        elif event == "failure":
            lines.append("Ошибок нет")
    if _sum(rows, "retry"):
        lines.extend([f'Повторных попыток: {_sum(rows, "retry")}',
                      f'Скачано после повтора: {_sum(rows, "recovered")}'])
    return lines


def _render(section, start, end, compare):
    rows, audience = _data(start, end)
    title = TITLES.get(section, 'Платформа ' + PLATFORM_NAMES.get(section[9:], 'Другое') if section.startswith('platform_') else 'Обзор')
    lines = [title, f'{start.isoformat() if start else "За всё время"} — {end.isoformat()} (UTC)']
    if section == 'audience':
        lines += _audience_lines(audience)
        days = max(1, (end - start).days + 1) if start else None
        if days:
            for key, label in [('user', 'Пользователей'), ('group', 'Групп')]:
                lines.append(f'{label} в среднем за день: {audience.get(key, (0, 0, 0, 0))[3] / days:.1f}')
    elif section in ('home', 'downloads') or section.startswith('platform_'):
        if section.startswith('platform_'):
            rows = [r for r in rows if r[2] == section[9:]]
        req, ok, fail = (_sum(rows, x) for x in ('request', 'success', 'failure'))
        lines += [f'Запросы: {req}', f'Успешно: {ok}', f'Ошибки: {fail}', f'Успех от запросов: {ok / req * 100:.1f}%' if req else 'Успех от запросов: —', f'Попадания в кеш: {_sum(rows, "cache")}']
        successful = [r for r in rows if r[1] == 'success']
        lines.append(f'Объём успешных отправок: {sum(r[8] for r in successful)} байт')
        cached_size = sum(r[8] for r in rows if r[1] == 'cache')
        cached_count = _sum(rows, 'cache')
        successful_with_size = [r for r in successful if r[8] > 0]
        successful_count = sum(r[6] for r in successful_with_size)
        if cached_count and not cached_size and successful_count:
            estimate = sum(r[8] for r in successful_with_size) * cached_count // successful_count
            lines.append(f'Экономия трафика (оценка): {estimate} байт')
        else:
            lines.append(f'Экономия трафика: {cached_size} байт')
        if section.startswith('platform_'):
            lines += _error_lines(rows)
        if section == 'home':
            lines += _audience_lines(audience)
        else:
            lines += ['Источники запросов:'] + _dimensions(rows, 3, ENTRY_NAMES)
            lines += ['Режимы запросов:'] + _dimensions(rows, 4, MODE_NAMES)
    elif section == 'platforms':
        counts = Counter()
        for r in rows:
            if r[1] == 'request': counts[r[2]] += r[6]
        maximum = max(counts.values(), default=0)
        lines += [f'{PLATFORM_NAMES.get(name, "Другое")}: {n} {_bar(n, maximum)}' for name, n in counts.most_common()] or ['Нет данных']
    elif section == 'features':
        lines += [f'{label}: {_sum(rows, event)}' for event, label in [('start','Запуски'), ('photo','Фото'), ('video','Видео'), ('album','Альбомы'), ('audio','Аудио'), ('voice','Голосовые'), ('document','Документы'), ('animation','Анимации'), ('text','Текст'), ('recognition','Распознавания'), ('match','Найдено совпадений')]]
        lines += [f"Фрагменты без совпадений: {_sum(rows, 'music_miss')}",
                  f"Распознавания из кэша: {_sum(rows, 'music_cache')}"]
        failures = Counter()
        for row in rows:
            if row[1] == "music_error":
                failures[row[5]] += row[6]
        if failures:
            lines.append("Сбои распознавания")
            lines.extend(f"{REASON_NAMES[reason]}: {count}" for reason, count in failures.most_common())
    elif section == 'inline':
        lines += [f'{label}: {_sum(rows, event)}' for event, label in [('inline_query','Запросы'), ('preview','Предпросмотры'), ('unavailable','Недоступно'), ('chosen','Выбрано')]]
        lines.append(f'Успешно: {_sum([r for r in rows if r[3] == "inline"], "success")}')
        checks = [r for r in rows if r[1] in ('preview', 'unavailable') and r[7] > 0]
        count = sum(r[6] for r in checks)
        lines.append(f'Время проверки: {sum(r[7] for r in checks) / count:.0f} мс в среднем' if count else 'Время проверки: нет данных')
    elif section == 'errors':
        for platform, label in PLATFORM_NAMES.items():
            selected = [r for r in rows if r[2] == platform]
            total = _sum(selected, "request")
            failed = _sum(selected, "failure")
            if total or failed:
                rate = f" ({failed / total:.1%})" if total else ""
                lines.append(f"{label}: {failed} из {total}{rate}")
        lines += _error_lines(rows)
    elif section == 'performance':
        for event, label in [('queue_ms','Очередь'), ('download_ms','Загрузка'), ('prepare_ms','Подготовка'), ('delivery_ms','Отправка')]:
            selected = [r for r in rows if r[1] == event]
            count = sum(r[6] for r in selected)
            elapsed = sum(r[7] for r in selected)
            lines.append(f'{label}: {elapsed / count:.0f} мс в среднем' if count else f'{label}: —')
    elif section == 'chart':
        counts = Counter()
        for r in rows:
            if r[1] == 'request': counts[r[0][11:13]] += r[6]
        maximum = max(counts.values(), default=0)
        if counts:
            lines += [f'{hour}:00 {counts[hour]} {_bar(counts[hour], maximum)}' for hour in sorted(counts)]
            peak = ', '.join(hour + ':00' for hour in sorted(counts) if counts[hour] == maximum)
            lines.append(f'Пик: {peak} UTC · запросов за период — {maximum}')
        else:
            lines.append('Нет данных')
    if compare and start:
        length = (end - start).days + 1
        if start == date.min:
            lines.append('Предыдущий период недоступен')
        else:
            prev_end = start - timedelta(days=1)
            prev_start = date.fromordinal(max(1, start.toordinal() - length))
            prev_rows, prev_audience = _data(prev_start, prev_end)
            if section.startswith('platform_'):
                prev_rows = [r for r in prev_rows if r[2] == section[9:]]
            qualifier = ' (сокращён)' if start.toordinal() - length < 1 else ''
            lines.append(f'Предыдущий период{qualifier}: запросы {_sum(prev_rows, "request")}, успешно {_sum(prev_rows, "success")}, ошибки {_sum(prev_rows, "failure")}')
            if section in ('home', 'audience'):
                lines += _audience_lines(prev_audience)
    return '\n'.join(lines)[:3800]


async def render(section: str, start: date | None, end: date, compare: bool = False) -> str:
    if start and start > end:
        raise ValueError('start must not be after end')
    return await asyncio.to_thread(_render, section, start, end, compare)


def _csv(start, end):
    rows, _ = _data(start, end)
    analytics._ensure_init()
    with analytics._connect() as con:
        daily = con.execute('''SELECT a.day, a.kind, COUNT(*), SUM(CASE WHEN u.first_day = a.day THEN 1 ELSE 0 END) FROM active_days a JOIN audience u ON u.kind=a.kind AND u.identifier=a.identifier WHERE a.day BETWEEN ? AND ? GROUP BY a.day,a.kind ORDER BY a.day,a.kind''', ((start or date.min).isoformat(), end.isoformat())).fetchall()
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['hour_utc', 'event', 'platform', 'entry', 'mode', 'reason', 'count', 'elapsed_ms', 'size_bytes'])
    writer.writerows(rows)
    for day, kind, active, new in daily:
        for metric, count in [('active', active), ('new', new), ('returning', active - new)]:
            writer.writerow([day, 'audience_' + kind + '_' + metric, '', '', '', '', count, 0, 0])
    return output.getvalue().encode('utf-8-sig')


async def export_csv(start: date | None, end: date) -> bytes:
    if start and start > end:
        raise ValueError('start must not be after end')
    return await asyncio.to_thread(_csv, start, end)


def _health():
    analytics._ensure_init()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime('%Y-%m-%dT%H:00:00Z')
    with analytics._connect() as con:
        rows = con.execute("SELECT platform,event,SUM(count) FROM aggregates WHERE hour >= ? AND event IN ('success','failure') GROUP BY platform,event", (cutoff,)).fetchall()
    result = {}
    for platform, event, count in rows:
        if platform in settings.RETIRED:
            continue
        ok, fail = result.get(platform, (0, 0))
        result[platform] = (ok + (count if event == 'success' else 0), fail + (count if event == 'failure' else 0))
    return result


async def health() -> dict[str, tuple[int, int]]:
    return await asyncio.to_thread(_health)

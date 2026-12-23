"""Read reports from one SQLite snapshot, with no message bodies in any export."""

import datetime as dt
from collections import Counter, defaultdict
from sqlite3 import Connection
from statistics import median

from sno.application.access import Access, Role, describe_roles
from sno.application.reporting import Period, Report, ReportLimit, Section, Table, local_day
from sno.presentation import MOSCOW, stamp
from sno.sqlite.database import setting

ACTIONS = {
    "access_denied": "Отказ в доступе",
    "role_change": "Изменение ролей",
    "role_link": "Подготовка ссылки-приглашения",
    "role_request": "Заявка на доступ",
    "role_approve": "Заявка одобрена",
    "role_decline": "Заявка отклонена",
    "ticket_take": "Обращение взято в работу",
    "ticket_begin": "Диалог начат",
    "ticket_reply": "Ответ подтверждён",
    "ticket_close": "Обращение закрыто",
    "ticket_requeue": "Обращение возвращено в очередь",
    "contact_request": "Нажатие «Автор»",
    "contact_details": "Запрос карточки автора",
    "history_open": "Открытие истории модератором",
    "history_item": "Открытие реплики модератором",
    "history_export": "Запрос выгрузки истории",
    "subscribe": "Подписка на тему",
    "unsubscribe": "Отписка от темы",
    "post_publish": "Публикация",
    "post_schedule": "Пост запланирован",
    "post_unschedule": "Пост снят с таймера",
    "migration": "Миграция",
    "rollback_request": "Запрос возврата",
    "rollback": "Возврат к старому режиму",
    "report_request": "Запрос отчёта",
    "report_delivery": "Выдача отчёта",
}
OUTCOMES = {
    "ok": "Успех",
    "denied": "Доступ отклонён",
    "requested": "Запрошено",
    "failed": "Ошибка",
    "username": "Есть @username",
    "id": "Ссылка по ID",
    "private": "Профиль закрыт",
    "unavailable": "Профиль недоступен",
}
USAGE = ("contact_request", "contact_details", "history_open", "history_item", "history_export")
MAX_DETAIL_ROWS = 30_000


def load_report(db: Connection, section: Section, period: Period, now: int, access: Access) -> Report:
    section.require(access)
    period.validate(now)
    service = Reports(db, period, now, access.allows(Role.AUDITOR))
    return service.build(section)


class Reports:
    def __init__(self, db: Connection, period: Period, now: int, named: bool):
        self.db = db
        self.period = period
        self.start, end = period.bounds
        self.end = min(end, now + 1)
        self.now = now
        self.named = named
        self.metrics = {}

    def query(self, sql: str, *params):
        return [tuple(row) for row in self.db.execute(sql, params)]

    def build(self, section: Section):
        groups = {
            Section.TICKETS: self.tickets,
            Section.TEAM: self.team,
            Section.SUBSCRIPTIONS: self.subscriptions,
            Section.POSTS: self.posts,
            Section.USAGE: self.usage,
            Section.AUDIT: self.audit,
        }
        tables = (
            [table for key, build in groups.items() if key != Section.AUDIT for table in build()]
            if section == Section.OVERVIEW
            else groups[section]()
        )
        since = int(setting(self.db, "reporting_since", str(self.now)))
        note = (
            f"Пассивный сбор событий и посещений ведётся с {stamp(since)} МСК. "
            "Операционные записи доступны с момента их появления в базе."
        )
        return Report(section, self.period, self.now, tables, self.metrics, note)

    def tickets(self):
        rows = self.query(
            """WITH submitted AS (
                   SELECT ticket,min(created) AS sent FROM entries
                   WHERE side='student' AND draft=0 GROUP BY ticket
               ), timeline AS (
                   SELECT c.id,c.person,c.topic,c.alias,c.status,s.sent,
                          lag(s.sent) OVER (PARTITION BY c.person,c.topic ORDER BY s.sent,c.id) AS previous
                   FROM submitted s JOIN cases c ON c.id=s.ticket WHERE s.sent>=? AND s.sent<?
               )
               SELECT t.id,t.topic,t.alias,t.status,t.sent,t.previous,e.created,
                      coalesce(cast(e.author AS text),''),
                      coalesce(nullif(s.label,''),nullif(p.alias,''),'')
               FROM timeline t LEFT JOIN entries e ON e.id=(
                   SELECT entry.id FROM entries entry WHERE entry.ticket=t.id AND entry.side='team'
                   AND entry.draft=0 AND entry.created<? ORDER BY entry.created,entry.id LIMIT 1
               ) LEFT JOIN staff s ON s.person=e.author LEFT JOIN people p ON p.id=e.author
               WHERE t.sent>=? ORDER BY t.sent,t.id LIMIT ?""",
            self.start - 7 * 86400,
            self.end,
            self.now + 1,
            self.start,
            MAX_DETAIL_ROWS + 1,
        )
        if len(rows) > MAX_DETAIL_ROWS:
            raise ReportLimit("Слишком много обращений. Выберите более короткий период.")
        waiting = self.db.execute(
            """SELECT count(*) FROM cases c WHERE status IN ('open','working')
               AND NOT EXISTS (SELECT 1 FROM entries e WHERE e.ticket=c.id AND e.side='team' AND e.draft=0)"""
        ).fetchone()[0]
        self.metrics["Обращения"] = len(rows)
        self.metrics["Ждут ответа"] = waiting
        buckets = defaultdict(Counter)
        topics = defaultdict(Counter)
        hours = Counter()
        hourly_delays = defaultdict(list)
        details = []
        delays = []
        for number, topic, alias, status, sent, previous, answer, responder, responder_name in rows:
            local = dt.datetime.fromtimestamp(sent, MOSCOW)
            day = local.date().isoformat()
            hours[local.hour] += 1
            repeat = previous is not None and sent - previous <= 7 * 86400
            delay = round(max(0, answer - sent) / 60, 1) if answer is not None else None
            if delay is not None:
                delays.append(delay)
                hourly_delays[local.hour].append(delay)
            for counts in (buckets[day], topics[topic]):
                counts["total"] += 1
                counts["answered"] += answer is not None
                counts["repeat"] += repeat
                if sent <= self.now - 86400:
                    counts["eligible"] += 1
                    counts["day"] += answer is not None and answer - sent <= 86400
            if self.named:
                state = {
                    "open": "Ждёт ответа",
                    "working": "В работе",
                    "answered": "Есть ответ",
                    "closed": "Закрыто",
                }
                details.append(
                    (
                        number,
                        stamp(sent),
                        topic,
                        alias or "Без имени",
                        state.get(status, status),
                        delay,
                        responder,
                        responder_name,
                    )
                )
        self.metrics["До первого ответа"] = f"{median(delays):.1f} мин" if delays else None
        columns = ("Обращения", "С ответом", "Повторные за 7 дней", "Ответ за сутки, %")

        def breakdown(groups):
            return [
                (
                    key,
                    c["total"],
                    c["answered"],
                    c["repeat"],
                    round(100 * c["day"] / c["eligible"], 1) if c["eligible"] else None,
                )
                for key, c in sorted(groups.items())
            ]

        for i in range((self.period.last - self.period.first).days + 1):
            buckets[local_day(self.start + i * 86400).isoformat()]
        result = [
            Table(
                "Обращения по дням",
                ("Дата, МСК", *columns),
                breakdown(buckets),
                "Ответ за сутки считается среди вопросов, поступивших как минимум сутки назад. "
                "Повтор — обращение того же человека по той же теме в течение семи дней.",
            ),
            Table("Обращения по темам", ("Тема", *columns), breakdown(topics)),
            Table(
                "Пиковые часы",
                ("Час МСК", "Новых обращений", "Медиана до первого ответа, мин"),
                [
                    (hour, hours[hour], median(hourly_delays[hour]) if hourly_delays[hour] else None)
                    for hour in range(24)
                ],
            ),
            Table(
                "Вложения",
                ("Тип", "Сообщений с файлом", "Уникальных файлов", "Байт в уникальных файлах"),
                self.query(
                    """WITH media AS (
                           SELECT file,count(*) AS entries,CASE
                               WHEN json_type(payload,'$.live_photo') IS NOT NULL THEN 'Живые фото'
                               WHEN json_type(payload,'$.photo') IS NOT NULL THEN 'Фото'
                               WHEN json_type(payload,'$.animation') IS NOT NULL THEN 'GIF'
                               WHEN json_type(payload,'$.video_note') IS NOT NULL THEN 'Видеокружки'
                               WHEN json_type(payload,'$.video') IS NOT NULL THEN 'Видео'
                               WHEN json_type(payload,'$.audio') IS NOT NULL THEN 'Аудио'
                               WHEN json_type(payload,'$.voice') IS NOT NULL THEN 'Голосовые'
                               WHEN json_type(payload,'$.sticker') IS NOT NULL THEN 'Стикеры'
                               ELSE 'Документы'
                           END AS kind FROM entries WHERE file IS NOT NULL AND draft=0
                           AND created>=? AND created<? GROUP BY file,kind
                       )
                       SELECT kind,sum(entries),count(*),sum(length(content)) FROM media
                       JOIN files ON files.id=media.file GROUP BY kind ORDER BY sum(entries) DESC,kind""",
                    self.start,
                    self.end,
                ),
                "По опубликованным репликам за период, без содержимого файлов.",
            ),
        ]
        if self.named:
            result.append(
                Table(
                    "Детали обращений",
                    (
                        "№",
                        "Поступило, МСК",
                        "Тема",
                        "Подпись",
                        "Статус сейчас",
                        "До первого ответа, мин",
                        "ID первого ответившего",
                        "Первый ответил",
                    ),
                    details,
                )
            )
            result.append(
                Table(
                    "Дольше всего без ответа",
                    ("№", "Поступило, МСК", "Тема", "Подпись", "Ожидание, ч"),
                    [
                        (number, stamp(sent), topic, alias or "Без имени", round((self.now - sent) / 3600, 1))
                        for number, sent, topic, alias in self.query(
                            """SELECT c.id,min(e.created),c.topic,c.alias FROM cases c
                               JOIN entries e ON e.ticket=c.id AND e.side='student' AND e.draft=0
                               WHERE c.status IN ('open','working') AND NOT EXISTS (
                                   SELECT 1 FROM entries r WHERE r.ticket=c.id AND r.side='team' AND r.draft=0
                               ) GROUP BY c.id ORDER BY min(e.created),c.id LIMIT 30""",
                        )
                    ],
                    "До 30 текущих обращений, ожидающих первого ответа, независимо от выбранных дат.",
                )
            )
        return result

    def team(self):
        if self.named:
            rows = self.query(
                """WITH work AS (
                       SELECT author AS person,count(*) AS replies FROM entries
                       WHERE side='team' AND draft=0 AND created>=? AND created<? GROUP BY author
                   ), current AS (
                       SELECT assigned AS person,count(*) AS pending FROM cases
                       WHERE assigned IS NOT NULL AND status IN ('working','open') GROUP BY assigned
                   ), staff_ids AS (SELECT person FROM work UNION SELECT person FROM current)
                   SELECT cast(i.person AS text),coalesce(nullif(s.label,''),nullif(p.alias,''),''),
                          coalesce(w.replies,0),coalesce(c.pending,0)
                   FROM staff_ids i LEFT JOIN work w USING(person) LEFT JOIN current c USING(person)
                   LEFT JOIN staff s USING(person) LEFT JOIN people p ON p.id=i.person
                   ORDER BY w.replies DESC,i.person""",
                self.start,
                self.end,
            )
            result = [
                Table("Работа команды", ("Telegram ID", "Имя", "Реплик за период", "В работе сейчас"), rows)
            ]
        else:
            result = [
                Table(
                    "Работа команды",
                    ("Дата, МСК", "Реплик СНО", "Сотрудников с ответами"),
                    self.query(
                        """SELECT date(created,'unixepoch','+3 hours'),count(*),count(DISTINCT author)
                   FROM entries WHERE side='team' AND draft=0 AND created>=? AND created<?
                   GROUP BY 1 ORDER BY 1""",
                        self.start,
                        self.end,
                    ),
                )
            ]
        result.append(
            Table(
                "Движение обращений",
                ("Действие", "Событий", "Уникальных обращений"),
                [
                    (ACTIONS[action], count, unique)
                    for action, count, unique in self.query(
                        """SELECT action,count(*),count(DISTINCT target) FROM audit_events WHERE occurred>=?
                   AND occurred<? AND action IN ('ticket_take','ticket_begin','ticket_close','ticket_requeue')
                   GROUP BY action ORDER BY action""",
                        self.start,
                        self.end,
                    )
                ],
                "Переходы с начала сбора аудита.",
            )
        )
        return result

    def subscriptions(self):
        return [
            Table(
                "Подписчики по темам",
                ("Тема", "Доступно сейчас", "Подписок", "Отписок"),
                self.query(
                    """WITH current AS (
                       SELECT s.topic,count(*) AS reachable FROM subscriptions s JOIN people p ON p.id=s.person
                       WHERE p.blocked=0 GROUP BY s.topic
                   ), changes AS (
                       SELECT target,sum(action='subscribe') AS added,sum(action='unsubscribe') AS removed
                       FROM audit_events WHERE action IN ('subscribe','unsubscribe') AND occurred>=?
                       AND occurred<? GROUP BY target
                   )
                   SELECT t.title,coalesce(c.reachable,0),coalesce(ch.added,0),coalesce(ch.removed,0)
                   FROM topics t LEFT JOIN current c ON c.topic=t.id LEFT JOIN changes ch ON ch.target=t.id
                   ORDER BY c.reachable DESC,t.id""",
                    self.start,
                    self.end,
                ),
                "Доступно сейчас означает, что Telegram ещё не сообщил боту о блокировке. "
                "Изменения считаются за выбранный период с начала сбора событий.",
            ),
            Table(
                "Пересечения тем",
                ("Первая тема", "Вторая тема", "Общих подписчиков"),
                self.query(
                    """SELECT t.title,u.title,count(*) FROM subscriptions a JOIN subscriptions b
                   ON a.person=b.person AND a.topic<b.topic
                   JOIN people p ON p.id=a.person AND p.blocked=0
                   JOIN topics t ON t.id=a.topic JOIN topics u ON u.id=b.topic
                   GROUP BY a.topic,b.topic ORDER BY count(*) DESC,t.id,u.id LIMIT 30""",
                ),
                "До 30 самых частых пар среди текущих подписок.",
            ),
        ]

    def posts(self):
        author = (
            ",cast(p.author AS text),coalesce(nullif(s.label,''),nullif(u.alias,''),'')" if self.named else ""
        )
        rows = self.query(
            f"""SELECT p.id,p.published,coalesce((SELECT group_concat(t.title,', ') FROM post_topics pt
                   JOIN topics t ON t.id=pt.topic WHERE pt.post=p.id),''),
                   count(q.id),coalesce(sum(q.status='done'),0),coalesce(sum(q.status='failed'),0),
                   coalesce(sum(q.status='ready'),0),coalesce(sum(q.status='skipped'),0)
                   {author}
                FROM posts p LEFT JOIN queue q ON q.post=p.id
                LEFT JOIN staff s ON s.person=p.author LEFT JOIN people u ON u.id=p.author
                WHERE p.status='sent' AND p.published>=? AND p.published<?
                GROUP BY p.id ORDER BY p.published,p.id LIMIT ?""",
            self.start,
            self.end,
            MAX_DETAIL_ROWS + 1,
        )
        if len(rows) > MAX_DETAIL_ROWS:
            raise ReportLimit("Слишком много рассылок. Выберите более короткий период.")
        self.metrics["Принято Telegram"] = sum(row[4] for row in rows)
        columns = (
            "№ поста",
            "Публикация, МСК",
            "Темы",
            "Записей в очереди",
            "Принято",
            "Ошибок",
            "Ожидает",
            "Пропущено",
        )
        if self.named:
            columns += ("ID автора поста", "Имя автора")
        return [
            Table(
                "Рассылки",
                columns,
                [(num, stamp(when), *data) for num, when, *data in rows],
                "«Принято» подтверждает ответ Telegram API. Даты импортированных постов могут совпадать "
                "с датой переноса. Итоги доставки отражают текущее состояние.",
            )
        ]

    def usage(self):
        first, last = self.period.first.isoformat(), self.period.last.isoformat()
        return [
            Table(
                "Активность в личке",
                ("Дата, МСК", "Уникальных пользователей"),
                self.query(
                    "SELECT day,count(*) FROM daily_activity WHERE day>=? AND day<=? GROUP BY day ORDER BY day",
                    first,
                    last,
                ),
                "Один пользователь за день учитывается один раз. За весь период — "
                f"{self.db.execute('SELECT count(DISTINCT person) FROM daily_activity WHERE day>=? AND day<=?', (first, last)).fetchone()[0]}.",
            ),
            Table(
                "Использование функций",
                ("Действие", "Результат", "Событий", "Людей", "Обращений"),
                [
                    (ACTIONS[action], OUTCOMES[result], count, unique, cases)
                    for action, result, count, unique, cases in self.query(
                        f"""SELECT action,outcome,count(*),count(DISTINCT actor),count(DISTINCT target)
                        FROM audit_events WHERE action IN ({",".join("?" for _ in USAGE)})
                        AND occurred>=? AND occurred<? GROUP BY action,outcome ORDER BY action,outcome""",
                        *USAGE,
                        self.start,
                        self.end,
                    )
                ],
                "Запрос карточки фиксирует результат поиска. Переход на профиль Telegram клиент боту не сообщает.",
            ),
        ]

    def audit(self):
        rows = self.query(
            """WITH events(id,occurred,actor,action,target,outcome,detail) AS (
                   SELECT a.id,a.occurred,CASE WHEN c.person=a.actor THEN NULL ELSE a.actor END,
                          a.action,a.target,a.outcome,
                          CASE WHEN c.person=a.actor THEN 'Автор обращения' ELSE a.detail END
                   FROM audit_events a LEFT JOIN cases c
                     ON a.target=c.id AND a.action IN ('ticket_close','history_export')
                   WHERE a.occurred>=? AND a.occurred<? AND a.action NOT IN ('subscribe','unsubscribe')
                     AND NOT (a.action='history_export' AND c.person IS a.actor)
                   UNION ALL
                   SELECT id,created,actor,'role_change',person,'ok',printf('%d → %d',previous,current)
                   FROM role_changes WHERE created>=? AND created<?
               )
               SELECT e.occurred,e.actor,s.label,e.action,e.target,e.outcome,e.detail
               FROM events e LEFT JOIN staff s ON s.person=e.actor ORDER BY e.occurred DESC,e.id DESC LIMIT ?""",
            self.start,
            self.end,
            self.start,
            self.end,
            MAX_DETAIL_ROWS + 1,
        )
        if len(rows) > MAX_DETAIL_ROWS:
            raise ReportLimit("Слишком много событий аудита. Выберите более короткий период.")
        return [
            Table(
                "Журнал безопасности",
                ("Время, МСК", "Telegram ID", "Исполнитель", "Действие", "ID объекта", "Результат", "Детали"),
                [
                    (
                        stamp(at),
                        str(actor) if actor is not None else "",
                        label
                        or (
                            ("Автор обращения" if detail == "Автор обращения" else "Система")
                            if actor is None
                            else ""
                        ),
                        ACTIONS.get(action, action),
                        str(target) if target is not None else "",
                        OUTCOMES.get(outcome, outcome),
                        " → ".join(describe_roles(Role(int(mask))) for mask in detail.split(" → "))
                        if action == "role_change"
                        else detail,
                    )
                    for at, actor, label, action, target, outcome, detail in rows
                ],
                "Журнал включает историю изменений ролей. Динамика подписок доступна в сводке по темам.",
            )
        ]

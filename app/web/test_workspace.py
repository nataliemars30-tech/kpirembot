"""Private Mini App data. The scheduler always uses the production pool."""
from contextlib import asynccontextmanager
from datetime import date, timedelta

import asyncpg

from app import db
from app.config import DATABASE_URL
from app.utils import today


class TestWorkspace:
    def __init__(self):
        self.pools = {}

    @asynccontextmanager
    async def open(self, telegram_id: int):
        test_pool = self.pools.get(telegram_id)
        if test_pool is None:
            async with db.pool().acquire() as conn, conn.transaction():
                schema = f"ren_test_{telegram_id:d}"
                # Serialize initialization across API requests and deployment instances.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", schema)
                test_pool = self.pools.get(telegram_id)
                if test_pool is None:
                    await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            if test_pool is None:
                async with db.pool().acquire() as conn, conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", schema)
                    test_pool = self.pools.get(telegram_id)
                    if test_pool is None:
                        test_pool = await asyncpg.create_pool(
                            min_size=0, max_size=3, server_settings={"search_path": schema},
                            **db.connection_options(),
                        )
                        try:
                            with db.use_pool(test_pool):
                                await db.init_db()
                                await seed(telegram_id)
                        except BaseException:
                            test_pool.terminate()
                            raise
                        self.pools[telegram_id] = test_pool
        with db.use_pool(test_pool):
            yield


async def seed(telegram_id: int):
    current = date.fromisoformat(today())
    ds = current.isoformat()
    tomorrow = (current + timedelta(days=1)).isoformat()
    async with db.pool().acquire() as conn, conn.transaction():
        if await conn.fetchval("SELECT 1 FROM users WHERE telegram_id = $1", telegram_id):
            return
        await conn.execute("INSERT INTO settings (key, value) VALUES ('test_sample_date', $1)", ds)
        director, kristina, anya, arsen = [
            await conn.fetchval(
                """INSERT INTO users (telegram_id, name, role, schedule_start_date)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                tid, name, role, start,
            )
            for tid, name, role, start in (
                (telegram_id, "Директор", "director", None),
                (-1, "Кристина", "florist", (current - timedelta(days=20)).isoformat()),
                (-2, "Аня", "florist", (current - timedelta(days=21)).isoformat()),
                (-3, "Арсен", "florist", None),
            )
        ]
        rows = [
            (director, ds, "10:00", "Проверить остатки упаковки и лент", "custom", "pending", 1, 30, 0, "private"),
            (kristina, ds, "11:00", "ТОП-18", "standard", "pending", 1, 15, 0, "all"),
            (kristina, ds, "12:00", "Витрина · проверка", "standard", "pending", 1, 30, 1, "all"),
            (kristina, ds, "13:00", "Вода · смена воды", "standard", "pending", 3, 180, 0, "all"),
            (arsen, ds, "14:00", "Забрать коробки со склада", "custom", "pending", 2, 45, 0, "all"),
            (anya, tomorrow, "11:00", "ТОП-18", "standard", "pending", 1, 15, 0, "all"),
            (anya, tomorrow, "12:00", "Витрина · проверка", "standard", "pending", 1, 30, 1, "all"),
        ]
        for offset in range(1, min(current.day, 11)):
            day = (current - timedelta(days=offset)).isoformat()
            fid = anya if offset % 2 else kristina
            rows.extend([
                (fid, day, "11:00", "ТОП-18", "standard", "done", 1, 15, 0, "all"),
                (fid, day, "12:00", "Витрина · проверка", "standard",
                 "missed" if offset % 4 == 0 else "done", 1, 30, 1, "all"),
                (fid, day, "15:00", "Подготовить цветы для заказа", "custom",
                 "done", 7 + offset % 4, 120, 0, "all"),
            ])
        await conn.executemany(
            """INSERT INTO tasks (assigned_to, date, scheduled_time, title, type, status, points,
                                  duration_min, require_photo, visibility, created_by, kind, mandatory)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$5,
                       CASE WHEN $5 = 'standard' THEN 1 ELSE 0 END)""",
            [row + (director,) for row in rows],
        )
        await conn.execute(
            """INSERT INTO bouquets (florist_id, price, sold_price, status, sold_at)
               VALUES ($1,5200,5200,'sold_studio',$2), ($1,3400,3400,'sold_flowwow',$3)""",
            kristina, f"{ds} 10:35", f"{ds} 11:10",
        )
        await conn.execute(
            """INSERT INTO orders (date,time,type,client,delivery,composition,has_card,card_text,
                                   comment,budget_mode,amount,amount_max,prepaid,refs)
               VALUES ($1,'17:00','wedding','Тест · свадебный букет','Доставка','Каллы, розы и эвкалипт',
                       1,'Счастья и тепла!','Собрать к 16:30','range',15000,18000,8000,$3),
                      ($1,'19:00','regular','Тест · вечерний заказ','Самовывоз · Студия',
                       'Ранункулюсы и розы',0,'','','from',5000,NULL,2500,$4),
                      ($2,'13:00','regular','Тест · зимняя композиция','Доставка',
                       'Нобилис и хлопок',0,'','','up_to',5000,NULL,2000,$4)""",
            ds, tomorrow, '["/static/test-bouquet-1.jpg","/static/test-bouquet-2.jpg"]',
            '["/static/test-bouquet-2.jpg"]',
        )

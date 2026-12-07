#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""培训师系统数据库：trainers / trainees / bindings 三表，建在 data/stats.db"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'crawler'))
from db import get_db  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS trainers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL UNIQUE,
    nickname TEXT NOT NULL,
    hall_name TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS trainees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL UNIQUE,
    nickname TEXT NOT NULL,
    hall_name TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trainer_id INTEGER NOT NULL REFERENCES trainers(id),
    trainee_id INTEGER NOT NULL REFERENCES trainees(id),
    bind_type TEXT NOT NULL DEFAULT 'trainer',   -- trainer(培训师) / sister(姐妹团三胎)
    bound_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    unbound_at TIMESTAMP,
    note TEXT
);

-- 生效绑定的唯一索引在 _migrate 中建（兼容老库先补 bind_type 列）

CREATE INDEX IF NOT EXISTS idx_bindings_trainer ON bindings(trainer_id, unbound_at);

-- 学员当月等级记录：速查时 upsert，支撑「当月解锁名额、次月掉级重置」
CREATE TABLE IF NOT EXISTS trainee_level_monthly (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trainee_uid TEXT NOT NULL,
    month TEXT NOT NULL,                 -- YYYY-MM
    best_level TEXT,                     -- 当月查到的最高周等级
    best_rank INTEGER DEFAULT 0,
    last_week_level TEXT,                -- 最近一次查到的当周等级
    last_daily_task_count INTEGER,       -- 最近一次查到的每日任务完成次数
    last_queried_at TEXT,
    UNIQUE(trainee_uid, month)
);

-- 奖励发放记录：达标自动生成 pending，人工标记 granted，UNIQUE 防重
CREATE TABLE IF NOT EXISTS reward_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    binding_id INTEGER NOT NULL REFERENCES bindings(id),
    trainee_uid TEXT NOT NULL,
    trainer_id INTEGER NOT NULL,
    reward_key TEXT NOT NULL,
    reward_label TEXT,
    amount REAL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending / granted
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    granted_at TIMESTAMP,
    UNIQUE(binding_id, reward_key)
);

CREATE TABLE IF NOT EXISTS reward_preview_drafts (
    bind_type TEXT NOT NULL,
    date_text TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (bind_type, date_text)
);

CREATE TABLE IF NOT EXISTS home_banners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    subtitle TEXT DEFAULT '',
    image_path TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'none',
    sort INTEGER DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ecology_weekly (
    uid TEXT NOT NULL,
    week_start TEXT NOT NULL,
    nickname TEXT,
    hall_name TEXT,
    captain_type TEXT,
    level TEXT,
    level_change INTEGER DEFAULT 0,
    eco_grade TEXT,
    eco_grade_change INTEGER DEFAULT 0,
    score REAL,
    flow REAL,
    expense_ratio REAL,
    active_hall REAL,
    event_score REAL,
    board_score REAL,
    acquire_score REAL,
    arpu_score REAL,
    maintain_score REAL,
    back_score REAL,
    home_score REAL,
    hints_json TEXT,
    eco_items_json TEXT,
    raw_json TEXT,
    queried_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (uid, week_start)
);
"""


def _migrate(conn):
    """老库补列/改索引"""
    cols = {r[1] for r in conn.execute('PRAGMA table_info(trainers)').fetchall()}
    if 'base_slots' not in cols:
        conn.execute('ALTER TABLE trainers ADD COLUMN base_slots INTEGER NOT NULL DEFAULT 2')
    if 'role' not in cols:
        # role: trainer(培训师) / sister(姐妹团姐姐)
        conn.execute("ALTER TABLE trainers ADD COLUMN role TEXT NOT NULL DEFAULT 'trainer'")
    if 'password_hash' not in cols:
        # 用户端账号密码（哈希存储，不可逆；管理员设置/重置，用户可自改）
        conn.execute('ALTER TABLE trainers ADD COLUMN password_hash TEXT')
    if 'sister_qualified' not in cols:
        conn.execute('ALTER TABLE trainers ADD COLUMN sister_qualified INTEGER NOT NULL DEFAULT 0')
    if 'trainer_qualified' not in cols:
        conn.execute('ALTER TABLE trainers ADD COLUMN trainer_qualified INTEGER NOT NULL DEFAULT 0')
    conn.execute("UPDATE trainers SET sister_qualified=1 WHERE role='sister'")
    conn.execute("UPDATE trainers SET trainer_qualified=1 WHERE role='trainer'")
    # 操作日志：谁（admin/portal/system）在何时对谁做了什么
    conn.execute('''CREATE TABLE IF NOT EXISTS operation_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor_type TEXT NOT NULL,
        actor_uid TEXT,
        action TEXT NOT NULL,
        bind_type TEXT,
        trainer_uid TEXT,
        trainee_uid TEXT,
        detail TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    bcols = {r[1] for r in conn.execute('PRAGMA table_info(bindings)').fetchall()}
    if 'bind_type' not in bcols:
        conn.execute("ALTER TABLE bindings ADD COLUMN bind_type TEXT NOT NULL DEFAULT 'trainer'")
    if 'weeks_consumed' not in bcols:
        # 每条绑定保存周数调整值；培训师奖励按妹妹全部历史绑定汇总，最多4周
        conn.execute('ALTER TABLE bindings ADD COLUMN weeks_consumed INTEGER NOT NULL DEFAULT 0')
    # 状态简化为 active(活跃)/inactive(退出)，老的 graduated 并入 inactive
    conn.execute("UPDATE trainees SET status='inactive' WHERE status='graduated'")
    mcols = {r[1] for r in conn.execute('PRAGMA table_info(trainee_level_monthly)').fetchall()}
    if 'last_retained' not in mcols:
        # 留存判定：排档大厅/当周等级全空 → 0，仅作人工跟进参考
        conn.execute('ALTER TABLE trainee_level_monthly ADD COLUMN last_retained INTEGER')
    tcols = {r[1] for r in conn.execute('PRAGMA table_info(trainees)').fetchall()}
    if 'protection_end' not in tcols:
        # 保护期结束时间（查询时同步到档案，绑定列表展示用）
        conn.execute('ALTER TABLE trainees ADD COLUMN protection_end TEXT')
    if 'prev_week_tasks' not in mcols:
        # 上周任务次数（任务档奖励口径 = 上周任务 + 当周牌子）
        conn.execute('ALTER TABLE trainee_level_monthly ADD COLUMN prev_week_tasks INTEGER')
    if 'best_rank_active' not in mcols:
        # 排档周最高等级：仅当周排档天数>0 的查询才计入名额贡献
        conn.execute('ALTER TABLE trainee_level_monthly ADD COLUMN best_rank_active INTEGER DEFAULT 0')
        conn.execute('ALTER TABLE trainee_level_monthly ADD COLUMN best_level_active TEXT')
        # 存量数据一次性回填：老记录没有排档天数字段，按已有等级计入
        conn.execute('UPDATE trainee_level_monthly SET best_rank_active=best_rank, best_level_active=best_level')
    # 唯一索引从「每妹妹一条生效」升级为「每妹妹每类型一条生效」
    idx = {r[1] for r in conn.execute("PRAGMA index_list(bindings)").fetchall()}
    if 'idx_bindings_active_trainee' in idx:
        conn.execute('DROP INDEX idx_bindings_active_trainee')
    conn.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_bindings_active
                    ON bindings(trainee_id, bind_type) WHERE unbound_at IS NULL''')


def _seed_home_banners(conn):
    if conn.execute('SELECT COUNT(*) FROM home_banners').fetchone()[0]:
        return
    rows = [
        ('新人培训中心', '', '/img/banner-learn.jpg', 'modal', 10),
        ('姐妹团 · 与姐妹同行', '', '/img/pkg-sister.jpg', 'modal', 20),
        ('培训师 · 带出王牌', '', '/img/pkg-trainer.jpg', 'modal', 30),
        ('保护期流水规则', '4 周保护期 · 达标奖励 155 元\n两种礼物模式对照', '/img/rule-protection.jpg', 'modal', 40),
        ('红线行为须知', '7 类高风险行为\n认清场景 · 保护自身权益', '/img/rule-redline.jpg', 'modal', 50),
    ]
    conn.executemany('''INSERT INTO home_banners (title, subtitle, image_path, action, sort)
                       VALUES (?, ?, ?, ?, ?)''', rows)


def init_trainer_db():
    conn = get_db()
    conn.executescript(DDL)
    _migrate(conn)
    _seed_home_banners(conn)
    conn.commit()
    conn.close()
    print('[OK] trainer tables initialized.')


if __name__ == '__main__':
    init_trainer_db()

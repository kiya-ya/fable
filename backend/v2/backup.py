#!/usr/bin/env python3
import os
import sqlite3
import threading
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB = os.path.join(PROJECT_ROOT, 'data', 'stats.db')
DEFAULT_BACKUP_DIR = os.path.join(PROJECT_ROOT, 'data', 'backups')


def create_backup(db_path=DEFAULT_DB, directory=DEFAULT_BACKUP_DIR, keep=30):
    os.makedirs(directory, exist_ok=True)
    filename = f"stats_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.db"
    target_path = os.path.join(directory, filename)
    source = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
        integrity = target.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError(f'备份完整性检查失败: {integrity}')
    finally:
        target.close()
        source.close()
    backups = sorted(
        (os.path.join(directory, name) for name in os.listdir(directory)
         if name.startswith('stats_') and name.endswith('.db')),
        key=os.path.getmtime,
        reverse=True,
    )
    for old in backups[keep:]:
        os.remove(old)
    return target_path


def backup_loop():
    while True:
        try:
            path = create_backup()
            print(f'[V2-Backup] 已备份并校验: {os.path.basename(path)}', flush=True)
        except Exception as exc:
            print(f'[V2-Backup-ERROR] {type(exc).__name__}', flush=True)
        time.sleep(24 * 60 * 60)


def start_backup_thread():
    threading.Thread(target=backup_loop, daemon=True).start()


if __name__ == '__main__':
    print(create_backup())

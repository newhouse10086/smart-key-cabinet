"""数据库重置脚本

删除云端、网关、设备模拟器的 .db 文件，
然后调用各自的 init_db() 重建空表和默认数据。

用法:
    python reset_db.py           # 重置全部三个库
    python reset_db.py cloud     # 仅重置云端
    python reset_db.py gateway   # 仅重置网关
    python reset_db.py device    # 仅重置设备模拟器
    python reset_db.py cloud gateway  # 组合指定
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

DB_TARGETS = {
    "cloud": {
        "db_path": ROOT / "apps" / "cloud" / "cloud.db",
        "env_key": "CLOUD_DB_PATH",
        "label": "云端 (cloud)",
    },
    "gateway": {
        "db_path": ROOT / "apps" / "gateway" / "gateway.db",
        "env_key": "GATEWAY_DB_PATH",
        "label": "网关 (gateway)",
    },
    "device": {
        "db_path": ROOT / "apps" / "sim_device" / "device_sim.db",
        "env_key": "SIM_DEVICE_DB_PATH",
        "label": "设备模拟器 (sim_device)",
    },
}

OUTBOX_DIR = ROOT / "apps" / "cloud" / "outbox_emails"


def delete_db(path: Path, label: str) -> None:
    if path.exists():
        path.unlink()
        print(f"  [x] 已删除 {label}: {path}")
    else:
        print(f"  [-] 不存在，跳过: {path}")


def init_cloud() -> None:
    os.environ.setdefault("CLOUD_DB_PATH", str(DB_TARGETS["cloud"]["db_path"]))
    from apps.cloud.main import init_db
    init_db()
    print("  [v] 云端 init_db() 完成")


def init_gateway() -> None:
    os.environ.setdefault("GATEWAY_DB_PATH", str(DB_TARGETS["gateway"]["db_path"]))
    from apps.gateway.main import init_db
    init_db()
    print("  [v] 网关 init_db() 完成")


def init_device() -> None:
    os.environ.setdefault("SIM_DEVICE_DB_PATH", str(DB_TARGETS["device"]["db_path"]))
    from apps.sim_device.main import init_db
    init_db()
    print("  [v] 设备模拟器 init_db() 完成")


INIT_FUNCS = {
    "cloud": init_cloud,
    "gateway": init_gateway,
    "device": init_device,
}


def clean_outbox() -> None:
    if not OUTBOX_DIR.exists():
        return
    count = 0
    for f in OUTBOX_DIR.iterdir():
        if f.is_file():
            f.unlink()
            count += 1
    if count:
        print(f"  [x] 已清理 outbox_emails/ 中 {count} 个文件")


def main() -> None:
    args = [a.lower() for a in sys.argv[1:]]
    if not args:
        targets = list(DB_TARGETS.keys())
    else:
        targets = []
        for a in args:
            if a in DB_TARGETS:
                targets.append(a)
            else:
                print(f"未知目标: {a}  (可选: cloud, gateway, device)")
                sys.exit(1)

    print(f"即将重置: {', '.join(DB_TARGETS[t]['label'] for t in targets)}")
    confirm = input("确认重置？所有数据将被清空 [y/N]: ").strip().lower()
    if confirm != "y":
        print("已取消")
        return

    # 1. 删除 db 文件
    print("\n--- 删除数据库文件 ---")
    for t in targets:
        info = DB_TARGETS[t]
        delete_db(info["db_path"], info["label"])

    # 2. 清理 outbox_emails
    if "cloud" in targets:
        clean_outbox()

    # 3. 重建
    print("\n--- 重建数据库 ---")
    for t in targets:
        INIT_FUNCS[t]()

    print("\n全部完成。")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""重置 MiMo2API 管理页 admin 密码（忘记密码 / 登录一直报“密码错误”时用）。

用法（在 MiMo2API 项目目录下执行）：
    python3 reset_admin_password.py            # 生成一个随机密码并打印
    python3 reset_admin_password.py 新密码      # 设置为你指定的密码

原理：直接调用应用自身的 ConfigManager 写 data/config.json，
密码按应用的加密规范落盘（enc:v1: + data/.secret_key），与管理页登录完全兼容。

⚠️ 请先停止正在运行的服务，执行本脚本后再启动，否则运行中的服务可能用
内存里的旧配置覆盖本次修改。
"""

import sys
import os
import secrets as _secrets

# ── 与 main.py 一致的自包含引导 ──
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "libs"))

from app.config import config_manager  # noqa: E402


def main() -> int:
    if len(sys.argv) > 1:
        new_pw = sys.argv[1]
    else:
        new_pw = "mimo-" + _secrets.token_urlsafe(9)
    if not new_pw:
        print("错误：密码不能为空")
        return 1

    old_was_default = config_manager.config.admin_password == "***"
    old_is_empty = config_manager.config.admin_password == ""

    config_manager.config.admin_password = new_pw
    config_manager.save()

    print("✅ admin 密码已重置并加密保存到 data/config.json")
    print("   用户名: admin")
    print("   新密码: %s" % new_pw)
    print()
    if old_is_empty:
        print("⚠️ 注意：原配置里的密码解密为空（多为 data/.secret_key 丢失/与 config.json 不配套）。")
        print("   账号凭证同样无法解密，请登录管理页重新导入 Cookie（serviceToken 等）。")
    elif old_was_default:
        print("ℹ️ 原密码是旧出厂默认值 '***'（当前版本默认为 admin/admin）。")
    print("请重启服务后用上面的账号密码登录，登录后可在管理页“设置 → 管理密码”修改。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

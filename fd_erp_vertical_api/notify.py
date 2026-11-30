"""买家通知邮件（change storefront-infra-wiring）。

SMTP（阿里云 DirectMail）可用时发送；未配置时静默跳过（能力未接线，不是失败）。
发送在后台线程执行，不阻塞下单/履约端点；失败只记数，不外抛。
"""
from __future__ import annotations

import smtplib
import ssl
import threading
from email.message import EmailMessage
from typing import Any

_state = {"sent": 0, "failed": 0, "skipped": 0}


def stats() -> dict[str, int]:
    return dict(_state)


def send(settings: Any, to: str, subject: str, body: str) -> bool:
    host = getattr(settings, "smtp_host", None)
    user = getattr(settings, "smtp_user", None)
    pwd = getattr(settings, "smtp_password", None)
    if not (host and user and pwd and to):
        _state["skipped"] += 1
        return False
    msg = EmailMessage()
    msg["From"] = getattr(settings, "notify_from", None) or user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    port = int(getattr(settings, "smtp_port", 465) or 465)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10,
                                  context=ssl.create_default_context()) as s:
                s.login(user, pwd)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(user, pwd)
                s.send_message(msg)
        _state["sent"] += 1
        return True
    except Exception:  # noqa: BLE001 通知失败不影响主流程
        _state["failed"] += 1
        return False


def send_async(settings: Any, to: str, subject: str, body: str) -> None:
    if not to:
        return
    threading.Thread(target=send, args=(settings, to, subject, body),
                     daemon=True).start()

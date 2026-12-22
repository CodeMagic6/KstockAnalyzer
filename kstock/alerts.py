"""信号告警推送：把扫描出的新信号推给用户。

设计要点：
- 只推「有方向且分数达标」的信号；
- 同一标的 + 周期 + 方向 + 阶段在去重窗口内只推一次，避免反复扫描刷屏；
- 渠道做成可插拔的 Channel：邮件（SMTP）、企业微信群机器人、Server酱、通用 Webhook，
  同一批信号会并发地发给所有已启用的渠道，单个渠道失败不影响其它渠道；
- 推送失败不影响扫描结果，错误以返回值交给界面，并写日志。
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Any, Iterable, Protocol

LOGGER = logging.getLogger(__name__)

DEFAULT_STATE = "journal/alert-state.json"
STATE_KEEP_DAYS = 7
DIRECTION_LABEL = {"long": "做多", "short": "做空"}
REGIME_LABEL = {
    "trend_up": "上升趋势",
    "trend_down": "下降趋势",
    "range": "震荡",
    "high_vol": "高波动",
}


@dataclass
class AlertMessage:
    """一条待发送的告警内容。"""

    subject: str
    body: str


class Channel(Protocol):
    """推送渠道：把一条消息发出去，失败就抛异常。"""

    name: str

    def send(self, message: AlertMessage) -> None: ...


@dataclass
class EmailChannel:
    """SMTP 邮件渠道。"""

    smtp_host: str
    smtp_port: int = 465
    username: str = ""
    password: str = ""
    from_addr: str = ""
    to_addrs: list[str] = field(default_factory=list)
    use_ssl: bool = True
    starttls: bool = True
    name: str = "email"

    def __post_init__(self) -> None:
        self.to_addrs = [str(addr).strip() for addr in self.to_addrs if str(addr).strip()]
        self.from_addr = self.from_addr or self.username

    @property
    def configured(self) -> bool:
        return bool(self.smtp_host and self.to_addrs and self.from_addr)

    def describe(self) -> dict[str, Any]:
        return {
            "host": self.smtp_host,
            "port": self.smtp_port,
            "use_ssl": self.use_ssl,
            "from": self.from_addr,
            "to": list(self.to_addrs),
            "configured": self.configured,
        }

    def send(self, message: AlertMessage) -> None:
        if not self.configured:
            raise RuntimeError(
                "邮件通道未配置完整：需要 smtp_host、from_addr/username、to_addrs"
            )
        mail = MIMEText(message.body, "plain", "utf-8")
        mail["Subject"] = Header(message.subject, "utf-8")
        mail["From"] = formataddr((str(Header("KStock 扫描", "utf-8")), self.from_addr))
        mail["To"] = ", ".join(self.to_addrs)

        client_class = smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP
        server = client_class(self.smtp_host, self.smtp_port, timeout=20)
        try:
            if not self.use_ssl and self.starttls:
                server.starttls()
            if self.username:
                server.login(self.username, self.password)
            server.sendmail(self.from_addr, self.to_addrs, mail.as_string())
        finally:
            try:
                server.quit()
            except smtplib.SMTPException:  # 已断开时 quit 会报错，无需处理
                pass


def _http_post(
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    form: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> str:
    """用标准库发一个 POST；非 2xx 直接抛错，返回值交给渠道自己判业务码。"""
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        content_type = "application/json; charset=utf-8"
    else:
        data = urllib.parse.urlencode(form or {}).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": content_type, "User-Agent": "KStock/0.3"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"网络错误：{exc.reason}") from exc


def _loads(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass
class WeComChannel:
    """企业微信群机器人（markdown 消息）。"""

    webhook: str
    name: str = "wecom"

    @property
    def configured(self) -> bool:
        return bool(self.webhook.strip())

    def describe(self) -> dict[str, Any]:
        return {"webhook_set": bool(self.webhook.strip()), "configured": self.configured}

    def send(self, message: AlertMessage) -> None:
        if not self.configured:
            raise RuntimeError("企业微信机器人未配置 webhook")
        content = f"## {message.subject}\n\n{message.body}"
        # 企业微信 markdown 上限 4096 字节，按字符截断留点余量
        if len(content) > 3800:
            content = content[:3800] + "\n…（内容过长已截断）"
        raw = _http_post(
            self.webhook.strip(),
            json_body={"msgtype": "markdown", "markdown": {"content": content}},
        )
        payload = _loads(raw)
        errcode = payload.get("errcode")
        if errcode not in (0, None):
            raise RuntimeError(f"企业微信返回 errcode={errcode} {payload.get('errmsg', '')}")


@dataclass
class ServerChanChannel:
    """Server酱（ServerChan Turbo / ³）推送。"""

    send_key: str
    name: str = "serverchan"

    @property
    def configured(self) -> bool:
        return bool(self.send_key.strip())

    def describe(self) -> dict[str, Any]:
        key = self.send_key.strip()
        return {
            "key_set": bool(key),
            "key_tail": key[-4:] if len(key) >= 4 else "",
            "configured": bool(key),
        }

    def _url(self) -> str:
        key = self.send_key.strip()
        # Server酱³ 的 key 形如 sctp1234tXXXX（uid + token），走 push.ft07.com；Turbo 走 sctapi.ftqq.com
        if key.lower().startswith("sctp"):
            uid, _, token = key[4:].partition("t")
            if uid and token:
                return f"https://{uid}.push.ft07.com/send/{token}.send"
        return f"https://sctapi.ftqq.com/{key}.send"

    def send(self, message: AlertMessage) -> None:
        if not self.configured:
            raise RuntimeError("Server酱未配置 SendKey")
        raw = _http_post(
            self._url(),
            form={"title": message.subject, "desp": message.body},
        )
        payload = _loads(raw)
        code = payload.get("code")
        if code not in (0, None):
            raise RuntimeError(f"Server酱返回 code={code} {payload.get('message', '')}")


@dataclass
class WebhookChannel:
    """通用 Webhook：POST 一段 JSON，方便接自建服务 / 钉钉中转 / n8n。"""

    url: str
    name: str = "webhook"

    @property
    def configured(self) -> bool:
        return bool(self.url.strip())

    def describe(self) -> dict[str, Any]:
        return {"url_set": bool(self.url.strip()), "configured": self.configured}

    def send(self, message: AlertMessage) -> None:
        if not self.configured:
            raise RuntimeError("Webhook 未配置 url")
        _http_post(
            self.url.strip(),
            json_body={
                "source": "kstock",
                "title": message.subject,
                "content": message.body,
                "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            },
        )


class Notifier:
    """把信号过滤、去重后分发到一个或多个渠道。"""

    def __init__(
        self,
        channels: Iterable[Channel] | None = None,
        *,
        min_score: float = 70.0,
        dedupe_hours: float = 12.0,
        max_per_message: int = 20,
        state_path: str | Path = DEFAULT_STATE,
    ) -> None:
        self.channels = list(channels or [])
        self.min_score = float(min_score)
        self.dedupe_hours = float(dedupe_hours)
        self.max_per_message = max(1, int(max_per_message))
        self.state_path = Path(state_path)

    @property
    def enabled(self) -> bool:
        return bool(self.channels)

    def describe(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "min_score": self.min_score,
            "dedupe_hours": self.dedupe_hours,
            "max_per_message": self.max_per_message,
            "channels": [
                {"name": channel.name, **channel.describe()}  # type: ignore[attr-defined]
                for channel in self.channels
            ],
        }

    def filter_signals(self, signals: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """筛掉观望、低分与去重窗口内已推过的信号，按分数从高到低返回。"""
        state = self._load_state()
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.dedupe_hours)
        fresh: list[dict[str, Any]] = []
        for signal in signals:
            if signal.get("direction") not in ("long", "short"):
                continue
            try:
                score = float(signal.get("score") or 0.0)
            except (TypeError, ValueError):
                continue
            if score < self.min_score:
                continue
            last = state.get(_key(signal))
            if last is not None and last > cutoff:
                continue
            fresh.append(signal)
        fresh.sort(key=lambda s: float(s.get("score") or 0.0), reverse=True)
        return fresh

    def push(self, signals: Iterable[dict[str, Any]], reason: str = "扫描完成") -> dict[str, Any]:
        """推一批信号；返回本次推送的统计与错误信息。"""
        signals = list(signals)
        fresh = self.filter_signals(signals)
        deduped = len(signals) - len(fresh)
        if not self.channels:
            return {
                "sent": 0,
                "considered": len(signals),
                "deduped": deduped,
                "throttled": 0,
                "channels": [],
                "errors": [],
                "message": "告警未启用：在「设置 → 告警推送」里打开总开关，并至少配好一个渠道",
            }
        if not fresh:
            return {
                "sent": 0,
                "considered": len(signals),
                "deduped": deduped,
                "throttled": 0,
                "channels": [],
                "errors": [],
                "message": f"没有需要推送的新信号（{deduped} 条分数不达标或已在 {self.dedupe_hours:g} 小时去重窗口内）",
            }

        limited = fresh[: self.max_per_message]
        message = build_message(limited, total=len(fresh), reason=reason)
        sent_ok, errors = self._dispatch(message)
        if sent_ok:
            self._mark_sent(limited)
        throttled = len(fresh) - len(limited)
        if sent_ok:
            summary = f"已推送 {len(limited)} 条信号到 {'/'.join(sent_ok)}"
            if throttled:
                summary += f"（另有 {throttled} 条因单封上限未列出）"
        else:
            summary = f"推送失败：{errors[0]}" if errors else "推送失败"
        return {
            "sent": len(limited) if sent_ok else 0,
            "considered": len(signals),
            "deduped": deduped,
            "throttled": throttled,
            "channels": sent_ok,
            "errors": errors,
            "message": summary,
        }

    def send_test(self) -> dict[str, Any]:
        """给所有已启用渠道发一条测试消息，不写入去重状态。"""
        if not self.channels:
            return {
                "sent": 0,
                "channels": [],
                "errors": [],
                "message": "告警未启用：在「设置 → 告警推送」里打开总开关，并至少配好一个渠道",
            }
        now = datetime.now().astimezone()
        message = AlertMessage(
            subject="[KStock] 告警测试",
            body=(
                "这是一条测试消息，收到说明 KStock 的告警渠道配置可用。\n\n"
                f"发送时间：{now:%Y-%m-%d %H:%M:%S %z}\n"
                f"分数门槛：{self.min_score:g}　去重窗口：{self.dedupe_hours:g} 小时\n"
            ),
        )
        sent_ok, errors = self._dispatch(message)
        return {
            "sent": 1 if sent_ok else 0,
            "channels": sent_ok,
            "errors": errors,
            "message": f"测试消息已发送（{'/'.join(sent_ok)}）" if sent_ok else f"发送失败：{errors[0] if errors else '未知错误'}",
        }

    def _dispatch(self, message: AlertMessage) -> tuple[list[str], list[str]]:
        sent_ok: list[str] = []
        errors: list[str] = []
        for channel in self.channels:
            try:
                channel.send(message)
                sent_ok.append(channel.name)
            except Exception as exc:  # 单个渠道失败不影响其他渠道
                LOGGER.warning("告警渠道 %s 发送失败: %s", channel.name, exc)
                errors.append(f"{channel.name}: {exc}")
        return sent_ok, errors

    def _mark_sent(self, signals: Iterable[dict[str, Any]]) -> None:
        state = self._load_state()
        now = datetime.now(timezone.utc)
        for signal in signals:
            state[_key(signal)] = now
        self._save_state(state)

    def _load_state(self) -> dict[str, datetime]:
        if not self.state_path.exists():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        state: dict[str, datetime] = {}
        for key, value in (raw or {}).items():
            try:
                ts = datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                continue
            state[str(key)] = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return state

    def _save_state(self, state: dict[str, datetime]) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_KEEP_DAYS)
        cleaned = {key: ts for key, ts in state.items() if ts > cutoff}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps({k: v.isoformat() for k, v in cleaned.items()}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            LOGGER.warning("告警去重状态写入失败: %s", exc)


def build_notifier(config: dict[str, Any], state_path: str | Path = DEFAULT_STATE) -> Notifier:
    """按配置组装 Notifier；未开启或配置不全时返回空渠道的 Notifier（enabled=False）。"""
    alerts = config.get("alerts") or {}
    channels: list[Channel] = []
    email = alerts.get("email") or {}
    if alerts.get("enabled") and email.get("enabled"):
        channel = EmailChannel(
            smtp_host=str(email.get("smtp_host") or ""),
            smtp_port=int(email.get("smtp_port") or 465),
            username=str(email.get("username") or ""),
            password=str(email.get("password") or os.environ.get("KSTOCK_SMTP_PASSWORD") or ""),
            from_addr=str(email.get("from_addr") or ""),
            to_addrs=list(email.get("to_addrs") or []),
            use_ssl=bool(email.get("use_ssl", True)),
            starttls=bool(email.get("starttls", True)),
        )
        if channel.configured:
            channels.append(channel)
        else:
            LOGGER.warning("alerts.email 已开启但配置不完整（缺 smtp_host / 发件人 / 收件人）")

    # 另外三个轻量渠道：只要总开关打开、渠道自身开启且填了地址就加进来
    if alerts.get("enabled"):
        wecom = alerts.get("wecom") or {}
        if wecom.get("enabled") and str(wecom.get("webhook") or "").strip():
            channels.append(WeComChannel(webhook=str(wecom["webhook"]).strip()))
        serverchan = alerts.get("serverchan") or {}
        if serverchan.get("enabled") and str(serverchan.get("send_key") or "").strip():
            channels.append(ServerChanChannel(send_key=str(serverchan["send_key"]).strip()))
        webhook = alerts.get("webhook") or {}
        if webhook.get("enabled") and str(webhook.get("url") or "").strip():
            channels.append(WebhookChannel(url=str(webhook["url"]).strip()))
    return Notifier(
        channels,
        min_score=float(alerts.get("min_score", 70.0)),
        dedupe_hours=float(alerts.get("dedupe_hours", 12.0)),
        max_per_message=int(alerts.get("max_per_message", 20)),
        state_path=state_path,
    )


def build_message(
    signals: list[dict[str, Any]], *, total: int, reason: str = "扫描完成"
) -> AlertMessage:
    """把信号列表渲染成纯文本邮件。"""
    now = datetime.now().astimezone()
    timeframes = "/".join(sorted({str(s.get("timeframe") or "1d") for s in signals}))
    subject = f"[KStock] {len(signals)} 个新信号 · {timeframes}"
    head = f"KStock 信号告警 · {now:%Y-%m-%d %H:%M} · {reason}"
    if total > len(signals):
        head += f"（本次共 {total} 个，以下为分数最高的 {len(signals)} 个）"
    lines = [head, ""]
    for index, signal in enumerate(signals, 1):
        name = str(signal.get("name") or "").strip()
        title = f"{index}. {signal.get('symbol')}" + (f" {name}" if name else "")
        direction = DIRECTION_LABEL.get(str(signal.get("direction")), str(signal.get("direction")))
        phase = signal.get("phase_label") or signal.get("phase") or "—"
        lines.append(title)
        lines.append(
            f"   方向：{direction}　分数 {_num(signal.get('score'), 1)}　"
            f"阶段：{phase}　周期：{signal.get('timeframe') or '1d'}"
        )
        lines.append(
            f"   现价 {_num(signal.get('price'))}　止损 {_num(signal.get('stop_loss'))}　"
            f"止盈 {_num(signal.get('take_profit'))}　RR {_num(signal.get('risk_reward'), 2)}"
        )
        regime = REGIME_LABEL.get(str(signal.get("regime")), str(signal.get("regime") or "—"))
        lines.append(
            f"   状态：{regime}　ADX {_num(signal.get('adx'), 1)}　"
            f"ATR {_pct(signal.get('atr_pct'))}　RSI {_num(signal.get('rsi'), 1)}"
        )
        lines.append("")
    lines.append("本邮件由 KStock 规则化扫描自动生成，仅供研究参考，不构成投资建议。")
    return AlertMessage(subject=subject, body="\n".join(lines))


def _key(signal: dict[str, Any]) -> str:
    return "|".join(
        str(signal.get(field) or "")
        for field in ("symbol", "timeframe", "direction", "phase")
    )


def _num(value: Any, digits: int | None = None) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if digits is not None:
        return f"{number:.{digits}f}"
    if abs(number) >= 1000:
        return f"{number:,.2f}"
    if abs(number) >= 1:
        return f"{number:.2f}"
    return f"{number:.4f}"


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return "—"

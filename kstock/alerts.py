"""信号告警推送：把扫描出的新信号通过邮件推给用户。

设计要点：
- 只推「有方向且分数达标」的信号；
- 同一标的 + 周期 + 方向 + 阶段在去重窗口内只推一次，避免反复扫描刷屏；
- 渠道做成可插拔的 Channel，目前实现 SMTP 邮件，企业微信/Server酱/Webhook 只留配置位；
- 推送失败不影响扫描结果，错误以返回值交给界面，并写日志。
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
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
    # 附件：(文件名, 内容, 子类型)，目前只用来挂「静态信号快照」页面
    attachment: tuple[str, str, str] | None = None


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
        if message.attachment is None:
            mail: MIMEText | MIMEMultipart = MIMEText(message.body, "plain", "utf-8")
        else:
            filename, content, subtype = message.attachment
            mail = MIMEMultipart("mixed")
            mail.attach(MIMEText(message.body, "plain", "utf-8"))
            part = MIMEText(content, subtype, "utf-8")
            # 用 RFC 2231 编码文件名，中文名在 QQ/163/Outlook/Gmail 里都不会乱码
            part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", filename))
            mail.attach(part)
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


class Notifier:
    """把信号过滤、去重后分发到一个或多个渠道。"""

    def __init__(
        self,
        channels: Iterable[Channel] | None = None,
        *,
        min_score: float = 70.0,
        dedupe_hours: float = 12.0,
        max_per_message: int = 20,
        phases: Iterable[str] | None = None,
        state_path: str | Path = DEFAULT_STATE,
        attach_snapshot: bool = True,
    ) -> None:
        self.channels = list(channels or [])
        self.min_score = float(min_score)
        self.dedupe_hours = float(dedupe_hours)
        self.max_per_message = max(1, int(max_per_message))
        # 邮件是否附带「静态信号快照」页面（HTML 附件，双击即可在浏览器打开）
        self.attach_snapshot = bool(attach_snapshot)
        # 只推这些阶段；空列表或含 "all" = 不过滤
        picked = {str(item).strip() for item in (phases or []) if str(item).strip()}
        self.phases = set() if not picked or "all" in picked else picked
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
            "phases": sorted(self.phases),
            "attach_snapshot": self.attach_snapshot,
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
            if self.phases and str(signal.get("phase") or "none") not in self.phases:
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
                "message": "告警未启用：在 config/default.yaml 的 alerts 段填好 SMTP 并设 enabled: true",
            }
        if not fresh:
            return {
                "sent": 0,
                "considered": len(signals),
                "deduped": deduped,
                "throttled": 0,
                "channels": [],
                "errors": [],
                "message": f"没有需要推送的新信号（{deduped} 条分数/阶段不达标或已在 {self.dedupe_hours:g} 小时去重窗口内）",
            }

        limited = fresh[: self.max_per_message]
        message = build_message(
            limited, total=len(fresh), reason=reason, attach=self.attach_snapshot
        )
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
        """发一封测试邮件，不写入去重状态。"""
        if not self.channels:
            return {
                "sent": 0,
                "channels": [],
                "errors": [],
                "message": "告警未启用：在 config/default.yaml 的 alerts 段填好 SMTP 并设 enabled: true",
            }
        now = datetime.now().astimezone()
        message = AlertMessage(
            subject="[KStock] 告警测试",
            body=(
                "这是一封测试邮件，收到说明 KStock 的邮件告警配置可用。\n\n"
                f"发送时间：{now:%Y-%m-%d %H:%M:%S %z}\n"
                f"分数门槛：{self.min_score:g}　去重窗口：{self.dedupe_hours:g} 小时\n"
                f"推送阶段：{'全部' if not self.phases else '、'.join(sorted(self.phases))}\n"
            ),
        )
        sent_ok, errors = self._dispatch(message)
        return {
            "sent": 1 if sent_ok else 0,
            "channels": sent_ok,
            "errors": errors,
            "message": "测试邮件已发送，请查收" if sent_ok else f"发送失败：{errors[0] if errors else '未知错误'}",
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
    return Notifier(
        channels,
        min_score=float(alerts.get("min_score", 70.0)),
        dedupe_hours=float(alerts.get("dedupe_hours", 12.0)),
        max_per_message=int(alerts.get("max_per_message", 20)),
        phases=list(alerts.get("phases") or []),
        state_path=state_path,
        attach_snapshot=bool(alerts.get("attach_snapshot", True)),
    )


def build_message(
    signals: list[dict[str, Any]], *, total: int, reason: str = "扫描完成", attach: bool = True
) -> AlertMessage:
    """把信号列表渲染成邮件：正文是纯文本摘要，附件是自包含的静态快照页面。"""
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
    if attach:
        lines.append("附件是这次扫描的静态快照（.html），用浏览器打开即可看到表格与逐条理由。")
    attachment = None
    if attach:
        filename = f"kstock-{now:%Y%m%d-%H%M}.html"
        attachment = (filename, render_snapshot(signals, total=total, reason=reason, now=now), "html")
    return AlertMessage(subject=subject, body="\n".join(lines), attachment=attachment)


def render_snapshot(
    signals: list[dict[str, Any]],
    *,
    total: int | None = None,
    reason: str = "扫描完成",
    now: datetime | None = None,
) -> str:
    """把一批信号渲染成自包含的静态 HTML（无外部 JS/CSS/图片，存下来也能直接打开）。

    样式照抄看盘界面的克制风格：一行一个信号，方向用颜色区分，逆风/去重这类提示用小标签，
    下面再列每条信号的理由，方便脱离网页也能复盘。
    """
    stamp = (now or datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M")
    timeframes = "/".join(sorted({str(s.get("timeframe") or "1d") for s in signals}))
    count = len(signals)
    head_meta = f"{stamp} · 周期 {timeframes or '—'} · 共 {count} 条"
    if total and total > count:
        head_meta += f"（本次扫描共 {total} 条，以下为分数最高的 {count} 条）"
    head_meta += f" · {reason}"

    rows: list[str] = []
    for index, signal in enumerate(signals, 1):
        direction = str(signal.get("direction") or "")
        tone = "long" if direction == "long" else ("short" if direction == "short" else "flat")
        phase = str(signal.get("phase_label") or signal.get("phase") or "—")
        conflict = float(signal.get("mtf_conflict") or 0.0) >= 1.0
        mtf = str(signal.get("mtf_dir") or "none")
        mtf_text = {"up": "↑", "down": "↓"}.get(mtf, "—")
        if conflict:
            mtf_text = f'<span class="warn">{mtf_text} 逆风</span>'
        cluster = int(signal.get("cluster_size") or 0)
        tags = []
        if cluster > 1:
            tags.append(f"同簇{cluster}")
        if signal.get("cluster_leader"):
            tags.append("龙头")
        if signal.get("divergence") not in (None, "", "none"):
            tags.append("背离")
        tags_html = "".join(f'<span class="tag">{_html(tag)}</span>' for tag in tags)
        rows.append(
            "<tr>"
            f'<td class="num">{index}</td>'
            f'<td class="sym">{_html(str(signal.get("symbol") or ""))}'
            f'<span class="name">{_html(str(signal.get("name") or ""))}</span></td>'
            f'<td class="{tone}">{DIRECTION_LABEL.get(direction, direction)}</td>'
            f'<td class="num">{_num(signal.get("score"), 1)}</td>'
            f"<td>{_html(phase)}{tags_html}</td>"
            f'<td class="num">{_num(signal.get("price"))}</td>'
            f'<td class="num">{_num(signal.get("stop_loss"))}</td>'
            f'<td class="num">{_num(signal.get("take_profit"))}</td>'
            f'<td class="num">{_num(signal.get("risk_reward"), 2)}</td>'
            f'<td>{_html(REGIME_LABEL.get(str(signal.get("regime")), str(signal.get("regime") or "—")))}</td>'
            f'<td class="num">{_num(signal.get("adx"), 1)}</td>'
            f'<td class="num">{_pct(signal.get("atr_pct"))}</td>'
            f'<td class="num">{_num(signal.get("rsi"), 1)}</td>'
            f"<td>{mtf_text}</td>"
            "</tr>"
        )

    cards: list[str] = []
    for index, signal in enumerate(signals, 1):
        name = str(signal.get("name") or "").strip()
        title = f'{index}. {_html(str(signal.get("symbol") or ""))}' + (f" {_html(name)}" if name else "")
        reasons = [str(item) for item in (signal.get("reasons") or []) if str(item).strip()]
        notes = [str(signal.get(key)) for key in ("phase_note",) if str(signal.get(key) or "").strip()]
        if float(signal.get("mtf_conflict") or 0.0) >= 1.0:
            label = str(signal.get("mtf_label") or "高一级周期")
            notes.append(f"{label}方向与本单相反（逆风），按设置可能被减分或强制观望")
        body = "".join(f"<li>{_html(item)}</li>" for item in reasons) or "<li>—</li>"
        notes_html = "".join(f'<p class="note">{_html(item)}</p>' for item in notes)
        cards.append(f'<div class="card"><h3>{title}</h3><ul>{body}</ul>{notes_html}</div>')

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KStock 信号快照 · {stamp}</title>
<style>
body{{margin:0;padding:28px;background:#f7f8fa;color:#1f2329;font:13px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
h1{{font-size:20px;margin:0 0 6px}} h2{{font-size:15px;margin:26px 0 10px}}
.meta{{color:#6b7280;font-size:12px;margin-bottom:16px}}
table{{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden}}
th,td{{padding:8px 10px;border-bottom:1px solid #eef0f3;text-align:left;white-space:nowrap}}
th{{background:#f3f4f6;color:#374151;font-weight:600;font-size:12px}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
td.sym{{font-weight:600}} td.sym .name{{color:#6b7280;font-weight:400;margin-left:6px;font-size:12px}}
.long{{color:#0b7a3b;font-weight:600}} .short{{color:#b91c1c;font-weight:600}} .flat{{color:#6b7280}}
.warn{{color:#b45309}} .tag{{display:inline-block;margin-left:4px;padding:0 5px;border-radius:4px;background:#eef2ff;color:#3730a3;font-size:11px}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:12px 16px;margin:10px 0}}
.card h3{{font-size:13px;margin:0 0 6px}} .card ul{{margin:0;padding-left:18px;color:#374151}}
.card .note{{margin:6px 0 0;color:#b45309;font-size:12px}}
footer{{margin-top:22px;color:#9ca3af;font-size:12px;line-height:1.8}}
</style></head><body>
<h1>KStock 信号快照</h1>
<div class="meta">{_html(head_meta)}</div>
<table>
<tr><th>#</th><th>标的</th><th>方向</th><th>分数</th><th>阶段</th><th>现价</th><th>止损</th><th>止盈</th><th>RR</th><th>状态</th><th>ADX</th><th>ATR%</th><th>RSI</th><th>高周期</th></tr>
{''.join(rows)}
</table>
<h2>逐条理由</h2>
{''.join(cards)}
<footer>
本页是扫描时刻的静态快照，行情不会自动刷新；数据由 KStock 规则化扫描生成，仅供研究参考，不构成投资建议。<br>
想要实时看盘与回测，打开 KStock 本地服务（默认 http://127.0.0.1:8848）。
</footer>
</body></html>"""


def _html(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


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

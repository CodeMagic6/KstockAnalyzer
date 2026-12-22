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
DIRECTION_LABEL = {"long": "做多", "short": "做空", "none": "观望"}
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

    版面按「券商晨报」的思路组织：报头（时间 + 条数 + 原因）、一行统计（多/空/平均分/最高分）、
    明细表（左侧色条区分方向，分数带细条，窄屏自动折成一条条卡片）、最后是逐条理由卡片。
    只用系统字体与内联样式，因此离线、手机、转发、打印都不会掉版。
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
        try:
            score_width = max(0.0, min(100.0, float(signal.get("score") or 0.0)))
        except (TypeError, ValueError):
            score_width = 0.0
        rows.append(
            f'<tr class="row-{tone}">'
            f'<td class="num idx" data-label="#">{index}</td>'
            f'<td class="sym" data-label="标的">{_html(str(signal.get("symbol") or ""))}'
            f'<span class="name">{_html(str(signal.get("name") or ""))}</span></td>'
            f'<td data-label="方向"><span class="chip {tone}">{DIRECTION_LABEL.get(direction, direction or "—")}</span></td>'
            f'<td class="num" data-label="分数">{_num(signal.get("score"), 1)}'
            f'<span class="meter" aria-hidden="true"><i style="width:{score_width:.0f}%"></i></span></td>'
            f'<td data-label="阶段">{_html(phase)}{tags_html}</td>'
            f'<td class="num" data-label="现价">{_num(signal.get("price"))}</td>'
            f'<td class="num" data-label="止损">{_num(signal.get("stop_loss"))}</td>'
            f'<td class="num" data-label="止盈">{_num(signal.get("take_profit"))}</td>'
            f'<td class="num" data-label="RR">{_num(signal.get("risk_reward"), 2)}</td>'
            f'<td data-label="状态">{_html(REGIME_LABEL.get(str(signal.get("regime")), str(signal.get("regime") or "—")))}</td>'
            f'<td class="num" data-label="ADX">{_num(signal.get("adx"), 1)}</td>'
            f'<td class="num" data-label="ATR%">{_pct(signal.get("atr_pct"))}</td>'
            f'<td class="num" data-label="RSI">{_num(signal.get("rsi"), 1)}</td>'
            f'<td data-label="高周期">{mtf_text}</td>'
            "</tr>"
        )

    cards: list[str] = []
    for index, signal in enumerate(signals, 1):
        name = str(signal.get("name") or "").strip()
        direction = str(signal.get("direction") or "")
        tone = "long" if direction == "long" else ("short" if direction == "short" else "flat")
        reasons = [str(item) for item in (signal.get("reasons") or []) if str(item).strip()]
        notes = [str(signal.get(key)) for key in ("phase_note",) if str(signal.get(key) or "").strip()]
        if float(signal.get("mtf_conflict") or 0.0) >= 1.0:
            label = str(signal.get("mtf_label") or "高一级周期")
            notes.append(f"{label}方向与本单相反（逆风），按设置可能被减分或强制观望")
        body = "".join(f"<li>{_html(item)}</li>" for item in reasons) or "<li>—</li>"
        notes_html = "".join(f'<p class="note">{_html(item)}</p>' for item in notes)
        cards.append(
            f'<article class="card {tone}">'
            f'<h3><span class="card-idx">{index:02d}</span>'
            f'{_html(str(signal.get("symbol") or ""))}'
            f'<span class="card-name">{_html(name)}</span>'
            f'<span class="chip {tone}">{DIRECTION_LABEL.get(direction, direction or "—")}</span></h3>'
            f"<ul>{body}</ul>{notes_html}</article>"
        )

    longs = sum(1 for s in signals if str(s.get("direction")) == "long")
    shorts = sum(1 for s in signals if str(s.get("direction")) == "short")
    scores = []
    for signal in signals:
        # 观望的信号分数是 0，混进平均分会把整页的「平均分」压得没有意义
        if str(signal.get("direction")) not in ("long", "short"):
            continue
        try:
            scores.append(float(signal.get("score") or 0.0))
        except (TypeError, ValueError):
            continue
    avg_score = f"{sum(scores) / len(scores):.1f}" if scores else "—"
    top = max(signals, key=lambda s: float(s.get("score") or 0.0), default=None) if signals else None
    top_text = f"{top.get('symbol')} {float(top.get('score') or 0.0):.0f}" if top else "—"
    cards_html = "".join(cards) or '<p class="empty">这次没有需要提示的信号。</p>'
    table_html = (
        '<table><thead><tr><th>#</th><th>标的</th><th>方向</th><th>分数</th><th>阶段</th>'
        "<th>现价</th><th>止损</th><th>止盈</th><th>RR</th><th>状态</th><th>ADX</th>"
        f"<th>ATR%</th><th>RSI</th><th>高周期</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
        if rows
        else '<p class="empty">这次没有可展示的信号行。</p>'
    )
    return _snapshot_html(
        stamp=stamp,
        head_meta=head_meta,
        table_html=table_html,
        cards_html=cards_html,
        longs=longs,
        shorts=shorts,
        avg_score=avg_score,
        top_text=top_text,
    )


_SNAPSHOT_CSS = """
:root{
  --paper:#f5f3ee; --card:#fffdf8; --ink:#191b1e; --muted:#6d675d;
  --line:#e3ddd0; --line-strong:#d3cabb;
  --long:#0f7148; --short:#a63a2c; --flat:#6d675d; --warn:#a8680f;
}
*{box-sizing:border-box}
body{margin:0;padding:40px 32px 56px;background:var(--paper);color:var(--ink);
  font:14px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}
.masthead{max-width:1180px;margin:0 auto 22px}
.eyebrow{font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:var(--muted)}
h1{font-size:30px;line-height:1.15;letter-spacing:-.01em;margin:8px 0 6px;font-weight:650}
.meta{color:var(--muted);font-size:12.5px;margin:0}
.stats{list-style:none;display:flex;flex-wrap:wrap;gap:0;margin:18px 0 0;padding:0;
  border-top:1px solid var(--line-strong);border-bottom:1px solid var(--line-strong)}
.stats li{flex:1 1 120px;padding:10px 16px 10px 0;border-right:1px solid var(--line)}
.stats li:last-child{border-right:0}
.stats b{display:block;font-size:19px;font-weight:600;font-variant-numeric:tabular-nums;letter-spacing:-.01em}
.stats span{font-size:11.5px;color:var(--muted);letter-spacing:.04em}
main{max-width:1180px;margin:0 auto}
.table-wrap{background:var(--card);border:1px solid var(--line-strong);border-radius:3px;overflow:auto}
table{border-collapse:collapse;width:100%;font-size:12.5px}
thead th{position:sticky;top:0;z-index:1;background:#efece4;color:#3c3831;font-weight:600;
  font-size:11px;letter-spacing:.06em;text-align:left;padding:9px 12px;white-space:nowrap;
  border-bottom:1px solid var(--line-strong)}
tbody td{padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:middle}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover{background:#fbf8f1}
td.num{text-align:right;font-variant-numeric:tabular-nums}
td.idx{color:var(--muted);font-variant-numeric:tabular-nums}
td.sym{font-weight:650;letter-spacing:.01em}
td.sym .name{display:block;color:var(--muted);font-weight:400;font-size:11px;letter-spacing:0}
.row-long td:first-child{box-shadow:inset 3px 0 0 var(--long)}
.row-short td:first-child{box-shadow:inset 3px 0 0 var(--short)}
.row-flat td:first-child{box-shadow:inset 3px 0 0 transparent}
.chip{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:600;
  border:1px solid currentColor;line-height:1.7}
.chip.long{color:var(--long)} .chip.short{color:var(--short)} .chip.flat{color:var(--flat)}
.meter{display:block;height:2px;margin-top:3px;background:var(--line);border-radius:2px;overflow:hidden}
.meter i{display:block;height:100%;background:currentColor;opacity:.55}
.warn{color:var(--warn);font-weight:600}
.tag{display:inline-block;margin-left:5px;padding:0 5px;font-size:10.5px;letter-spacing:.02em;
  color:#5d5648;background:#efeade;border-radius:2px;vertical-align:1px}
h2{font-size:13px;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);
  margin:34px 0 12px;font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line-strong);border-radius:3px;padding:13px 16px 15px;
  border-left:3px solid var(--line-strong)}
.card.long{border-left-color:var(--long)} .card.short{border-left-color:var(--short)}
.card h3{margin:0 0 8px;font-size:13px;font-weight:650;display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.card-idx{color:var(--muted);font-weight:500;font-variant-numeric:tabular-nums;font-size:11px}
.card-name{color:var(--muted);font-weight:400;font-size:11.5px;margin-left:-2px}
.card h3 .chip{margin-left:auto}
.card ul{margin:0;padding-left:16px;color:#33302a;font-size:12.5px}
.card li{margin:3px 0}
.card .note{margin:8px 0 0;padding-top:7px;border-top:1px dashed var(--line);
  color:var(--warn);font-size:11.5px}
.empty{background:var(--card);border:1px dashed var(--line-strong);border-radius:3px;
  padding:28px 20px;text-align:center;color:var(--muted);font-size:12.5px}
footer{max-width:1180px;margin:34px auto 0;padding-top:14px;border-top:1px solid var(--line-strong);
  color:var(--muted);font-size:11.5px;line-height:1.9}
@media (max-width:820px){
  body{padding:24px 16px 40px}
  h1{font-size:24px}
  .stats li{flex-basis:50%}
  table,tbody,tr,td{display:block;width:100%}
  thead{display:none}
  tbody tr{border-bottom:1px solid var(--line-strong);padding:10px 12px}
  tbody td{border:0;padding:3px 0;white-space:normal;display:flex;justify-content:space-between;gap:16px}
  tbody td::before{content:attr(data-label);color:var(--muted);font-size:11px;letter-spacing:.04em}
  td.sym .name{display:inline;margin-left:6px}
  tbody td:first-child{display:none}
  .meter{width:120px}
  .cards{grid-template-columns:1fr}
}
@media print{
  body{background:#fff;padding:0;font-size:11pt}
  thead th{position:static}
  .table-wrap,.card,.empty{border-color:#bbb;break-inside:avoid}
  .stats{border-color:#bbb}
  footer{margin-top:18px}
}
@media (prefers-reduced-motion:no-preference){
  tbody tr{transition:background-color .12s ease}
}
"""


def _snapshot_html(
    *,
    stamp: str,
    head_meta: str,
    table_html: str,
    cards_html: str,
    longs: int,
    shorts: int,
    avg_score: str,
    top_text: str,
) -> str:
    """拼出最终的静态页面：报头 + 统计条 + 明细表 + 逐条理由。"""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>KStock 信号快照 · {_html(stamp)}</title>
<style>{_SNAPSHOT_CSS}</style></head><body>
<header class="masthead">
  <div class="eyebrow">KStock · Signal Snapshot</div>
  <h1>{_html(stamp)}</h1>
  <p class="meta">{_html(head_meta)}</p>
  <ul class="stats">
    <li><b>{longs}</b><span>做多</span></li>
    <li><b>{shorts}</b><span>做空</span></li>
    <li><b>{_html(avg_score)}</b><span>平均分（有方向）</span></li>
    <li><b>{_html(top_text)}</b><span>最高分</span></li>
  </ul>
</header>
<main>
  <div class="table-wrap">{table_html}</div>
  <h2>逐条理由</h2>
  <div class="cards">{cards_html}</div>
</main>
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

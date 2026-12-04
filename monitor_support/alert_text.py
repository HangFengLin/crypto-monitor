"""Format notification text without loading configuration or sending messages."""

from __future__ import annotations

import time
from typing import Any

from .values import parse_float


def format_market_summary_line(symbol: str, ticker: dict[str, Any], funding: dict[str, Any]) -> str:
    price = ticker.get("lastPrice")
    price_change = ticker.get("priceChange")
    price_change_percent = ticker.get("priceChangePercent")
    funding_rate = funding.get("lastFundingRate")
    next_funding_time = funding.get("nextFundingTime")

    price_text = format_decimal(price)
    change_text = format_signed_decimal(price_change)
    percent_text = format_signed_percent(price_change_percent)
    funding_text = format_percent(funding_rate)
    next_funding_text = format_epoch_ms(next_funding_time)

    return (
        f"- {symbol}: 最新价 {price_text}，24h {change_text} ({percent_text})，"
        f"资金费率 {funding_text}，下次资金费 {next_funding_text}"
    )


def format_decimal(value: Any, digits: int = 8) -> str:
    number = parse_float(value)
    if number is None:
        return "--"
    return f"{number:,.{digits}f}".rstrip("0").rstrip(".")


def format_signed_decimal(value: Any, digits: int = 8) -> str:
    number = parse_float(value)
    if number is None:
        return "--"
    sign = "+" if number > 0 else ""
    return f"{sign}{format_decimal(number, digits)}"


def format_percent(value: Any, digits: int = 4) -> str:
    number = parse_float(value)
    if number is None:
        return "--"
    return f"{number * 100:.{digits}f}%"


def format_signed_percent(value: Any, digits: int = 2) -> str:
    number = parse_float(value)
    if number is None:
        return "--"
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.{digits}f}%"


def format_epoch_ms(value: Any) -> str:
    try:
        timestamp = int(value) / 1000
    except (TypeError, ValueError):
        return "--"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def format_alert_text(alert: dict[str, Any], *, default_interval: str) -> tuple[str, str]:
    if alert.get("type") == "observation_summary":
        return alert["title"], alert["body"]
    if alert.get("type") == "site_monitor":
        check = alert.get("check") or "site monitor"
        status = alert.get("status")
        if status == "recovered":
            title = f"站点监控恢复：{check}"
            body = f"{check} 已恢复正常。"
            if alert.get("url"):
                body += f"\n目标：{alert['url']}"
            return title, body

        title = f"站点监控告警：{check}"
        body_lines = [f"{check} 连续失败 {alert.get('consecutive_failures', '--')} 次。"]
        if alert.get("url"):
            body_lines.append(f"目标：{alert['url']}")
        if alert.get("status_code") is not None:
            body_lines.append(f"HTTP 状态：{alert['status_code']}")
        if alert.get("error"):
            body_lines.append(f"错误：{alert['error']}")
        body_lines.append("该提醒来自自用站点监控探针。")
        return title, "\n".join(body_lines)

    if alert.get("type") == "support":
        title = f"{alert['symbol']} {alert.get('interval', '')} 支撑提醒"
        action = {"broken": "报价跌破原支撑区", "retest": "再次接近支撑", "level_changed": "接近新支撑"}.get(
            alert.get("support_transition"), "接近支撑"
        )
        body = (
            f"{alert['symbol']} {alert.get('interval', '')} {action} {format_decimal(alert.get('support'))}，"
            f"当前价 {format_decimal(alert.get('price'))}，"
            f"距离 {format_signed_percent(alert.get('distance_pct'))}，"
            f"容差 {format_decimal(alert.get('tolerance_pct'), 2)}%。\n\n"
            "该提醒来自本地币种监控面板。"
        )
        return title, body

    if alert.get("type") == "indicator":
        title = f"{alert['symbol']} {alert.get('interval', '')} 指标提醒"
        body = (
            f"{alert['symbol']} {alert.get('interval', '')} 触发{alert.get('indicator_label', alert.get('indicator_name', '指标'))}，"
            f"参考价 {alert['price']:.8g}。\n\n"
            "该提醒来自本地币种监控面板。"
        )
        return title, body

    is_chanlun = alert.get("type") == "chanlun"
    title = f"{alert['symbol']} 缠论信号提醒" if is_chanlun else f"{alert['symbol']} 价格提醒"

    if is_chanlun:
        strength = alert.get("strength")
        strength_text = f"，强度 {strength:.2f}" if isinstance(strength, (int, float)) else ""
        stop_loss = alert.get("stop_loss")
        stop_text = f"，参考止损 {stop_loss:.8g}" if isinstance(stop_loss, (int, float)) else ""
        filter_text = f"\n过滤条件：{alert['filter']}" if alert.get("filter") else ""
        td_text = f"\nTD9：{alert['td_summary']}" if alert.get("td_summary") else ""
        body = (
            f"{alert['symbol']} {alert.get('interval', default_interval)} 出现{alert['signal_name']}，"
            f"参考价 {alert['price']:.8g}{strength_text}{stop_text}。"
            f"{filter_text}{td_text}\n\n"
            "该提醒来自本地缠论币种监控面板。"
        )
        return title, body

    direction_text = "高于" if alert.get("direction") == "above" else "低于"
    body = (
        f"{alert['symbol']} 当前价格 {alert['price']:.8g} 已{direction_text} "
        f"阈值 {alert['threshold']:.8g}。\n\n"
        "该提醒来自本地币种监控面板。"
    )
    return title, body

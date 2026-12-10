"""执行编排：抓取、策展、日发送流水线、周报、状态一览。"""
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import archive
import email_builder
import llm
import opportunities
import push
import sources
import state
from pool import CandidatePool
from sender import send_email
from sources import CST
from state import BASE_DIR, data_path
from store import SeenStore

log = logging.getLogger("day60s")


def _pool(cfg):
    """候选池保留期 = 抓取窗口 + 12h 余量，必须 >= 窗口，否则窗口配置被架空。"""
    retain = int((cfg.get("fetch") or {}).get("window_hours", 24)) + 12
    return CandidatePool(data_path("pool.json"), retain_hours=retain)


def _seen():
    return SeenStore(data_path("seen.json"))


def catalog_enabled(cfg):
    settings = cfg.get("catalog")
    if settings is None:
        return False
    if not isinstance(settings, dict):
        raise ValueError("catalog 必须是配置对象")
    path = settings.get("candidates_path")
    if path is not None and not isinstance(path, str):
        raise ValueError("catalog.candidates_path 必须是本地文件路径")
    return bool(path and path.strip())


def _catalog_snapshot(cfg):
    path = cfg["catalog"]["candidates_path"].strip()
    if "://" in path or path.replace("\\", "/").startswith("//"):
        raise ValueError("catalog.candidates_path 必须是本地文件路径")
    with (Path(BASE_DIR) / path).open(encoding="utf-8") as f:
        data = json.load(f)
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or not isinstance(data.get("items"), list)
            or not isinstance(data.get("tip", ""), str)):
        raise ValueError("共享候选快照格式错误，需 version: 1、items 列表与可选 tip 字符串")
    cutoff = state.parse_iso_timestamp(data.get("cutoff"))
    coverage = state.parse_iso_timestamp(data.get("coverage_start"))
    if coverage > cutoff or cutoff > datetime.now(CST):
        raise ValueError("共享候选快照覆盖时段或截止时间无效")

    fields = ("id", "catalog_id", "source_key", "source", "section", "title", "summary", "url")
    items = []
    for row in data["items"]:
        if (not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in fields)
                or any(not row[k].strip() for k in ("id", "catalog_id", "source_key", "title"))
                or "published" not in row):
            raise ValueError("共享候选快照条目格式错误")
        items.append({**{k: row[k] for k in fields},
                      "published": (state.parse_iso_timestamp(row["published"])
                                    if row["published"] is not None else None),
                      "first_seen": state.parse_iso_timestamp(row.get("first_seen"))})
    return cutoff, coverage, items, data.get("tip", "")


def _catalog_window(cfg):
    cutoff, coverage, items, tip = _catalog_snapshot(cfg)
    previous = state.catalog_cutoff()
    hours = int((cfg.get("fetch") or {}).get("window_hours", 24))
    if hours <= 0:
        raise ValueError("fetch.window_hours 必须为正数")
    lower = previous or datetime.now(CST) - timedelta(hours=hours)
    if cutoff <= lower:
        raise RuntimeError("共享候选快照截止时间没有推进或已超出启动窗口")
    if coverage > lower:
        raise RuntimeError("共享候选快照没有覆盖所需的发送窗口")
    return [it for it in items if lower < it["first_seen"] <= cutoff], tip, cutoff


def _catalog_url(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in ("http", "https") and parsed.hostname
                and parsed.username is None and not any(c.isspace() or c in '\\"<>' for c in url)):
            return url
    except ValueError:
        pass
    return ""


def _catalog_overrides(items, cfg):
    budget = cfg.get("budget") or {}
    default = next((name for name in ("国内", *budget) if budget.get(name, 0) > 0), "国内")
    overrides = {s["name"]: s for s in cfg.get("sources") or []}
    for item in items:
        local = overrides.get(item["source_key"], {})
        registry_section = item["section"]
        section = local.get("section") or registry_section
        if section not in budget:
            section = registry_section if registry_section in budget else default
        # 共享清单决定候选范围；发信配置只用于本地分栏、权重排序。
        item.update(section=section, weight=int(local.get("weight", 1)), url=_catalog_url(item["url"]))


class _CatalogSeenStore(SeenStore):
    def _load(self):
        # 共享预览/测试不能触发旧去重库的损坏自动归档。
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        if not isinstance(data, dict):
            raise ValueError("去重库必须是 JSON 对象")
        self.records = (data.get("records") or {}) if "records" in data else data
        self.titles = data.get("titles") or {} if "records" in data else {}
        if not isinstance(self.records, dict) or not isinstance(self.titles, dict):
            raise ValueError("去重库 records/titles 必须是 JSON 对象")


def _catalog_seen_id(item):
    return "catalog:" + item["catalog_id"]


def _curate_from_catalog(cfg, use_llm):
    items, tip, cutoff = _catalog_window(cfg)
    _catalog_overrides(items, cfg)
    seen = _CatalogSeenStore(Path(BASE_DIR) / "data" / "seen.json")
    items = [it for it in seen.filter_new(items) if _catalog_seen_id(it) not in seen.records]
    fetch = cfg.get("fetch") or {}
    deadline = datetime.now(CST) - timedelta(hours=int(fetch.get("window_hours", 24)))
    # Keep the original publication field unknown, but apply freshness to first observation.
    items = [it for it in items if (it["published"] or it["first_seen"]) >= deadline]
    items = sources.filter_fresh(items, {**cfg, "fetch": fetch})
    items = seen.filter_by_title(items, days=2)
    # 同一快照内保留一个条目，兼容两种 ID（包括镜像源）。
    kept, legacy_ids, catalog_ids = [], set(), set()
    for it in items:
        if it["id"] not in legacy_ids and it["catalog_id"] not in catalog_ids:
            kept.append(it)
            legacy_ids.add(it["id"])
            catalog_ids.add(it["catalog_id"])
    intro, sections = _curate(kept, cfg, seen, use_llm, diverse_fallback=True)
    if not any(sec["items"] for sec in sections):
        raise RuntimeError("共享候选快照未选出可发送条目")
    # 排序权重仅在邮件策展期间使用，不能写入存档或任何后续输出。
    for section in sections:
        for it in section["items"]:
            it.pop("weight", None)
    return intro, sections, tip, cutoff, seen


def crawl(cfg):
    """分时段抓取：结果并入候选池，供发送时策展使用。"""
    if catalog_enabled(cfg):
        raise RuntimeError("共享候选模式不执行 --crawl，请使用 --dry-run 检查快照")
    items = sources.fetch_all(cfg)
    if not items:
        raise RuntimeError("本次抓取所有源均失败，未入池任何内容")
    _pool(cfg).merge(items)


def dry_run(cfg):
    if catalog_enabled(cfg):
        items, _, cutoff = _catalog_window(cfg)
        log.info("dry-run: 共享候选截止 %s，发送窗口内 %d 条（未抓取）", cutoff.isoformat(), len(items))
        return
    items = sources.fetch_all(cfg)
    fresh = sources.filter_fresh(items, cfg)
    log.info("dry-run: 抓取 %d 条，时间窗过滤后 %d 条", len(items), len(fresh))
    for it in fresh[:5]:
        log.info("  示例 [%s/%s] %s", it["section"], it["source"], it["title"])


def curate_from_pool(cfg, use_llm=True, topup=True):
    """补抓并入池 -> 去重 -> 时间窗过滤 -> AI 策展。返回 (intro, sections, tip, pool)。"""
    if catalog_enabled(cfg):
        raise RuntimeError("共享候选模式不使用旧候选池")
    pool = _pool(cfg)
    if topup:  # 发送前最后补抓一轮，把最近几小时的新闻捞进来
        fresh = sources.fetch_all(cfg)
        if fresh:
            pool.merge(fresh)
        else:
            log.warning("补抓失败，仅使用候选池中已有内容")

    items = pool.items()
    if not items:
        raise RuntimeError("候选池为空且补抓失败，无法策展")
    tip = next((i.get("_tip") for i in items if i.get("_tip")), "")

    seen = _seen()
    items = seen.filter_new(items)
    items = sources.filter_fresh(items, cfg)
    items = seen.filter_by_title(items, days=2)  # 跨天主题去重
    intro, sections = _curate(items, cfg, seen, use_llm)
    return intro, sections, tip, pool


def _curate(items, cfg, seen, use_llm, *, diverse_fallback=False):
    if not items:
        raise RuntimeError("时间窗口内没有新内容，跳过本次推送")
    log.info("候选条目共 %d 条，开始策展", len(items))

    recent_titles = seen.recent_titles(days=2)
    llm_cfg = cfg.get("llm") or {}
    if not use_llm:
        llm_cfg = {**llm_cfg, "api_key": ""}
    curation_cfg = {k: cfg[k] for k in ("budget", "interests") if k in cfg}
    if diverse_fallback:
        curation_cfg["diverse_fallback"] = True
    intro, sections = llm.curate(items, {**curation_cfg, "llm": llm_cfg}, recent_titles=recent_titles)

    # 按 budget 键序排定版块顺序，不依赖 LLM 的返回顺序
    order = list((cfg.get("budget") or {}).keys())
    sections.sort(key=lambda s: order.index(s["name"]) if s["name"] in order else len(order))
    return intro, sections


def _wait_seconds_until(hhmm):
    """距今天内指定时刻的秒数；时刻已过或格式无效返回 0。"""
    try:
        h, m = str(hhmm).split(":")
        target = datetime.now(CST).replace(hour=int(h), minute=int(m),
                                           second=0, microsecond=0)
    except (ValueError, TypeError):
        return 0
    return max(0, int((target - datetime.now(CST)).total_seconds()))


def opportunity_cache_path(cfg):
    settings = cfg.get("opportunities") or {}
    return Path(BASE_DIR) / (settings.get("cache_path") or "data/opportunities.json")


def _load_opportunities(cfg, now, *, same_day=False):
    settings = cfg.get("opportunities")
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return []
    try:
        limit = max(0, int(settings.get("max_items", 2)))
        max_age = float(settings.get("max_age_hours", 36))
        if limit == 0 or not max_age > 0:
            return []
        return opportunities.load_cache(opportunity_cache_path(cfg), now,
                                        max_age_hours=max_age, same_day=same_day)[:limit]
    except (TypeError, ValueError, OverflowError):
        log.warning("机会版块配置无效，继续生成新闻简报")
        return []


def run_daily(cfg, send_test=False, no_llm=False, preview=False):
    """日发送流水线：策展 -> 渲染 -> （等待准点）-> 发送 -> 存档/推送/状态更新。

    preview 模式只生成 preview/preview.html（旧模式补抓照常入池）；
    send_test 模式真实发送但不记录去重、不清池、不写已发标记、不触发后置动作。
    """
    shared = catalog_enabled(cfg)
    formal = not (preview or send_test)
    if shared and formal and state.sent_today():
        log.info("今日简报已发送，共享候选模式跳过")
        return
    if shared:
        intro, sections, tip, cutoff, seen = _curate_from_catalog(cfg, not (no_llm or preview))
    else:
        intro, sections, tip, pool = curate_from_pool(cfg, use_llm=not no_llm)
    total = sum(len(s["items"]) for s in sections)
    log.info("策展完成：%d 个版块 %d 条", len(sections), total)

    # 准点发送：策展提前完成时，等到 send_at 再发出（重试预算因此可以前置）
    send_at = str((cfg.get("email") or {}).get("send_at") or "").strip()
    if send_at and not (preview or send_test):
        wait = _wait_seconds_until(send_at)
        if wait > 0:
            log.info("策展完成，等待 %d 秒至 %s 准点发送", wait, send_at)
            time.sleep(wait)

    # 时间戳与缓存时效都按实际发送（或预览）时刻计算。
    now = datetime.now(CST)
    cached = _load_opportunities(cfg, now, same_day=not (preview or send_test))
    html_text = email_builder.build_html(now, intro, sections, tip, opportunities=cached)
    if preview:
        preview_dir = os.path.join(BASE_DIR, "preview")
        os.makedirs(preview_dir, exist_ok=True)
        out = os.path.join(preview_dir, "preview.html")
        with open(out, "w", encoding="utf-8") as f:
            f.write(html_text)
        log.info("预览已生成: %s", out)
        return

    subject = email_builder.build_subject(now)
    plain_text = email_builder.build_plain(intro, sections, opportunities=cached)

    if shared and formal and state.sent_today():
        log.info("今日简报已发送，共享候选模式跳过")
        return
    send_email(cfg, subject, html_text, plain_text)
    if formal:
        selected = [it for sec in sections for it in sec["items"]]
        if shared:
            # SMTP 返回成功后先记录日期和截点，避免存档或去重失败引起重发。
            # SMTP 和本地落盘不在一个事务中，崩溃或 SMTP 回执丢失仍可能造成重复。
            state.mark_sent(catalog_cutoff=cutoff, now=now)
            seen.mark_seen(selected + [{**it, "id": _catalog_seen_id(it)} for it in selected])
        else:
            _seen().mark_seen(selected)
            pool.clear()
            state.mark_sent()
        archive.save_archive(now, sections, html_text)
        archive.write_feed(now, sections)
        push.push_digest(cfg, sections)  # 尽力而为，失败不影响邮件
    log.info("本次运行完成")


def weekly(cfg, use_llm=True):
    """汇总近 7 天存档，生成一周综述邮件。"""
    now = datetime.now(CST)
    archives = archive.load_recent_archives(7)
    if not archives:
        raise RuntimeError("近 7 天没有可用的每日存档，无法生成周报")
    lines = []
    for day in archives:
        for sec in day.get("sections", []):
            for it in sec.get("items", []):
                lines.append(f"[{day.get('date')}] {it.get('title')}")
    log.info("周报素材：%d 天共 %d 条头条", len(archives), len(lines))

    llm_cfg = cfg.get("llm") or {}
    if not use_llm:
        llm_cfg = {**llm_cfg, "api_key": ""}
    system = ("你是资深新闻编辑。基于一周内每天推送过的头条，写一份本周综述："
              "提炼 3~5 条主线（而非逐条罗列），说明趋势与关联。")
    user = ("一周头条（按天）：\n- " + "\n- ".join(lines) +
            "\n\n输出 JSON：{\"intro\":\"本周一句话总览，60字以内\","
            "\"highlights\":[{\"title\":\"主线标题\",\"detail\":\"120字以内的综述\"}]}")
    data = llm.chat_json(llm_cfg, system, user)
    highlights = data.get("highlights") or []
    if not highlights:
        raise RuntimeError("周报未生成有效内容")

    sections = [{"name": "一周综述",
                 "items": [{"id": f"w{i}", "title": str(h.get("title", ""))[:80],
                            "summary": str(h.get("detail", "")),
                            "source": "day60sMsg 周报", "url": "", "published": None}
                           for i, h in enumerate(highlights, 1)]}]
    intro = str(data.get("intro", "")).strip()
    start = (now - timedelta(days=6)).strftime("%m-%d")
    subject = f"每周要闻综述 | {start} ~ {now:%m-%d}"
    html_text = email_builder.build_html(now, intro, sections)
    send_email(cfg, subject, html_text, email_builder.build_plain(intro, sections))
    archive.save_archive(now, sections, html_text)
    log.info("周报已发送并存档")


def status(cfg):
    """只读状态一览：发送记录、池规模、去重库、存档、配置摘要。"""
    llm_cfg = cfg.get("llm") or {}
    print("== day60sMsg 运行状态 ==")
    print("时间      :", datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S %Z"))
    tz_ok = state.check_timezone()
    print("系统时区  :", datetime.now().astimezone().strftime("%Z %z"),
          "✅ 与程序一致" if tz_ok else "❌ 不一致！cron 触发时刻会偏移")
    print("今日已发送:", "是" if state.sent_today() else "否")
    marker = state._read_marker("last_sent.json")
    print("上次发送  :", marker.get("at", "无记录"))
    shared = catalog_enabled(cfg)
    if shared:
        cutoff, coverage, items, _ = _catalog_snapshot(cfg)
        print(f"共享候选  : {len(items)} 条（{coverage.isoformat()} ~ {cutoff.isoformat()}）")
        previous = state.catalog_cutoff()
        print("共享已发送截止:", previous.isoformat() if previous else "无记录")
        seen = _CatalogSeenStore(Path(BASE_DIR) / "data" / "seen.json")
    else:
        pool = _pool(cfg)
        print(f"候选池    : {len(pool.entries)} 条（保留 {pool.retain_hours:.0f}h）")
        seen = _seen()
    print(f"去重库    : {len(seen.records)} 条 id / {len(seen.titles)} 个主题")
    adir = os.path.join(BASE_DIR, "data", "archive")
    days = [f for f in sorted(os.listdir(adir)) if f.endswith(".json")] if os.path.isdir(adir) else []
    print(f"存档      : {len(days)} 天" + (f"（{days[0][:10]} ~ {days[-1][:10]}）" if days else ""))
    if not shared:
        enabled = [s["name"] for s in cfg["sources"] if s.get("enabled", True)]
        print(f"数据源    : {len(enabled)} 个启用 / {len(cfg['sources'])} 个配置")
    print("LLM       :", llm_cfg.get("model"), "| 备用:", llm_cfg.get("fallback_models"))
    print("兴趣主题  :", cfg.get("interests") or "未配置")
    pch = (cfg.get("push") or {}).get("channels") or {}
    print("推送渠道  :", ("、".join(pch) if pch else "未配置") +
          ("（已启用）" if (cfg.get("push") or {}).get("enabled") else "（未启用）"))
    err_log = os.path.join(BASE_DIR, "logs", "cron.err")
    if os.path.exists(err_log) and os.path.getsize(err_log):
        print("\n== cron.err 末尾 ==")
        with open(err_log, encoding="utf-8", errors="replace") as f:
            print("".join(f.readlines()[-8:]))

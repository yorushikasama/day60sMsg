"""day60sMsg 命令行入口：解析参数并调度 pipeline。

  python main.py --crawl      # 只抓取并入候选池（仅旧模式）
  python main.py --send       # 从共享快照或旧候选池策展，按 send_at 准点发送
  python main.py --send-if-needed  # 仅当今天尚未发送时执行 --send（补偿 cron 用）
  python main.py --preview    # 策展并生成 preview/preview.html（不发送、不记录去重）
  python main.py --preview-trial  # 独立扩源预览，不触碰正式池和发送状态
  python main.py --prepare-opportunities  # 从本地扩源快照生成机会缓存
  python main.py --send-test  # 发送验证 SMTP，不记录去重、不清池、不触发后置动作
  python main.py --weekly     # 汇总近 7 天存档，生成一周综述邮件
  python main.py --status     # 查看运行状态（不抓取不发送）
  python main.py --check-catalog-sources REGISTRY  # 只读比较实际生效的邮件信源与共享清单
  python main.py --dry-run    # 共享模式只检查快照；旧模式只抓取并打印统计
  python main.py --no-llm     # 本次跳过 AI，使用权重降级挑选
"""
import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import alerting
import config
import email_builder
import opportunities
import pipeline
import state
from sources import CST

log = logging.getLogger("day60s")


def setup_logging():
    # cron.err 只装报错堆栈，超过 2MB 轮转一次
    err_log = os.path.join(state.BASE_DIR, "logs", "cron.err")
    try:
        if os.path.exists(err_log) and os.path.getsize(err_log) > 2 * 1024 * 1024:
            os.replace(err_log, err_log + ".1")
    except OSError:
        pass
    log_dir = os.path.join(state.BASE_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(
                os.path.join(log_dir, f"{datetime.now(CST):%Y%m}.log"), encoding="utf-8"
            ),
        ],
    )


def build_parser():
    parser = argparse.ArgumentParser(description="每日要闻速览：候选快照或分时段抓取，定时策展发送")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--crawl", action="store_true", help="只抓取入池（仅旧模式）")
    group.add_argument("--send", action="store_true", help="策展并准点发送（默认行为）")
    group.add_argument("--send-if-needed", action="store_true",
                       help="仅当今天尚未发送时执行发送（补偿 cron 用）")
    group.add_argument("--preview-trial", action="store_true", help="抓取扩容试验源，只写试验预览")
    group.add_argument("--trial-replay", metavar="SNAPSHOT", help="离线回放扩源试验快照")
    group.add_argument("--trial-history", action="store_true", help="只读汇总最近 7 天的扩源实抓记录")
    group.add_argument("--prepare-opportunities", action="store_true", help="从本地扩源快照生成机会缓存")
    group.add_argument("--check-catalog-sources", type=Path, metavar="REGISTRY",
                       help="只读核对实际启用的邮件信源，不输出私有配置")
    parser.add_argument("--opportunity-snapshot", type=Path, metavar="SNAPSHOT", help="指定本地扩源快照")
    parser.add_argument("--trial-with-llm", action="store_true", help="显式调用已配置的模型写试验深读")
    parser.add_argument("--preview", action="store_true", help="只生成预览 HTML，不发送或写机会缓存")
    parser.add_argument("--send-test", action="store_true", help="发送验证，不记录去重、不清池")
    parser.add_argument("--weekly", action="store_true", help="汇总近 7 天存档，生成一周综述邮件")
    parser.add_argument("--status", action="store_true", help="查看运行状态（不抓取不发送）")
    parser.add_argument("--dry-run", action="store_true", help="共享模式只检查快照；旧模式只抓取并打印统计")
    parser.add_argument("--no-llm", action="store_true", help="跳过 AI，使用权重降级挑选")
    return parser


def _prepare_opportunities(cfg, snapshot_path, preview):
    from trial import _load_snapshot

    if snapshot_path is None:
        root = Path(state.BASE_DIR) / "preview" / "trial"
        # 实抓目录按时间命名，回放目录以 replay- 开头。
        snapshot_path = max(root.glob("[0-9]*/snapshot.json"), default=None)
        if snapshot_path is None:
            raise FileNotFoundError(f"{root} 下没有实抓快照；请先运行 --preview-trial")
    snapshot = _load_snapshot(snapshot_path)
    cache_path = pipeline.opportunity_cache_path(cfg)
    # 显式准备允许先审核素材，再通过配置开启日报展示。
    settings = {**(cfg.get("opportunities") or {}), "enabled": True}
    records = opportunities.generate(snapshot, {**cfg, "opportunities": settings},
                                     cache_path=cache_path, dry_run=preview)
    log.info("机会准备完成：%s，%d 条有效建议", snapshot_path, len(records))
    if preview:
        out = Path(state.BASE_DIR) / "preview" / "opportunities.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        intro = "机会栏预览：商业机会为初步推断。" if records else "本轮没有可展示的机会线索。"
        out.write_text(email_builder.build_html(datetime.now(CST), intro, [], opportunities=records),
                       encoding="utf-8")
        log.info("机会预览已生成：%s", out)


def _diff_registry_sources(cfg, registry_path):
    """比较邮件实际生效的信源与共享清单，只报名称与差异类别，不输出地址。

    返回 (缺失的启用源, 禁用的邮件专属源, 差异行)。
    差异行是 (源名, 类别)，类别取自：http（明文端点）、私网（环回或内网地址）、
    类型、参数、版块、端点。
    """
    import news_feed

    registry = news_feed.load_registry(registry_path)
    missing, extra_disabled, diffs = [], [], []
    for source in cfg.get("sources") or []:
        name = source.get("name", "?")
        if not source.get("enabled", True):
            if name in registry:
                extra_disabled.append(name)
            continue
        if name not in registry:
            missing.append(name)
            continue
        shared = registry[name]
        kinds = set()
        url = str(source.get("url") or "")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme == "http":
            kinds.add("http")
        # 环回、.local 或纯数字 IP 主机都视为私网（后者含 https 情形）。
        if host in ("127.0.0.1", "localhost") or host.endswith(".local") or (
                host and host.split(".")[0].isdigit()):
            kinds.add("私网")
        if source.get("type") != shared["type"]:
            kinds.add("类型")
        if source.get("query") != shared.get("query"):
            kinds.add("参数")
        if source.get("section") != shared["section"]:
            kinds.add("版块")
        if url != shared["url"] and "http" not in kinds:
            kinds.add("端点")  # 明文 http 已单独成类，不重复报端点差异
        diffs.extend((name, kind) for kind in sorted(kinds))
    return missing, extra_disabled, diffs


def _run_check_catalog_sources(args):
    """只读核对实际启用的邮件信源，不获取锁、不联网、不读私密配置值。"""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = config.load_config()
    missing, disabled, diffs = _diff_registry_sources(cfg, args.check_catalog_sources)
    for name in missing:
        print(f"[缺失] {name}")
    for name in disabled:
        print(f"[停用] {name}")
    for name, kind in diffs:
        print(f"[{kind}] {name}")
    if missing or disabled or diffs:
        return 1
    log.info("邮件信源与共享清单一致")
    return 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.prepare_opportunities:
        if (args.send_test or args.weekly or args.status or args.dry_run
                or args.no_llm or args.trial_with_llm):
            parser.error("--prepare-opportunities 不能与正式流程或试验选项组合")
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        try:
            _prepare_opportunities(config.load_config(), args.opportunity_snapshot, args.preview)
            return 0
        except Exception:
            log.exception("机会准备失败")
            return 1
    if args.opportunity_snapshot is not None:
        parser.error("--opportunity-snapshot 需要 --prepare-opportunities")
    if args.preview_trial or args.trial_replay or args.trial_history:
        if args.preview or args.send_test or args.weekly or args.status or args.dry_run or args.no_llm:
            parser.error("试验模式不能与正式流程或其选项组合")
        if args.trial_history and args.trial_with_llm:
            parser.error("--trial-history 不调用模型")
        import trial

        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        try:
            if args.trial_history:
                trial.show_history()
            else:
                trial.run(config.load_config(), replay=args.trial_replay, with_llm=args.trial_with_llm)
            return 0
        except Exception:
            log.exception("扩源试运行失败")
            return 1
    if args.trial_with_llm:
        parser.error("--trial-with-llm 需要 --preview-trial 或 --trial-replay")
    if args.check_catalog_sources is not None:
        if (args.send or args.send_if_needed or args.crawl or args.preview or args.send_test
                or args.weekly or args.status or args.dry_run or args.no_llm
                or args.preview_trial or args.trial_replay or args.trial_history
                or args.prepare_opportunities or args.trial_with_llm
                or args.opportunity_snapshot is not None):
            parser.error("--check-catalog-sources 不能与其他模式组合")
        try:
            return _run_check_catalog_sources(args)
        except Exception:
            log.exception("信源核对失败")
            return 1
    setup_logging()
    # 只有正式发送路径的失败才值得告警
    alertable = ((args.send or args.send_if_needed)
                 and not (args.preview or args.send_test or args.dry_run or args.status or args.weekly))

    if not state.acquire_lock():
        log.warning("已有实例在运行（30 分钟内），本次退出")
        return 0

    try:
        cfg = config.load_config()
        state.check_timezone()  # 时区漂移会导致 cron 触发时刻整体偏移，先自检

        if args.dry_run:
            pipeline.dry_run(cfg)
        elif args.crawl:
            pipeline.crawl(cfg)
            log.info("抓取入池完成")
        elif args.status:
            pipeline.status(cfg)
        elif args.weekly:
            pipeline.weekly(cfg, use_llm=not args.no_llm)
        else:
            if args.send_if_needed:
                if state.sent_today():
                    log.info("今日简报已发送，--send-if-needed 跳过")
                    return 0
                log.info("今日尚未发送，执行补偿发送")
            pipeline.run_daily(cfg, send_test=args.send_test,
                               no_llm=args.no_llm, preview=args.preview)
        return 0
    except Exception:
        log.exception("运行失败")
        if alertable:
            try:
                alerting.maybe_alert(config.load_config())
            except Exception:
                log.warning("失败告警邮件未能发送（忽略）")
        return 1
    finally:
        state.release_lock()


if __name__ == "__main__":
    sys.exit(main())

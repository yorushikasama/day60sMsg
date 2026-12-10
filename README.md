# day60sMsg · 每日要闻速览

每天早上 9 点自动抓取全球新闻，**AI 挑选最有价值的信息**，生成一封 60 秒能读完的简报邮件发送到 QQ 邮箱。邮件分为「国际要闻 / 国内动态 / 科技·大佬动向」三个版块，每条只有一句浓缩摘要。

## 工作流程

目标流程是统一采集公开资讯并写入同一个库：「日和」展示全部已收录的公开资讯，邮件只精选相邻两期之间收录、且仍符合时效的条目。邮件的配额、去重和摘要不影响网站。

在完成[网站与邮件联合切换](#网站与邮件联合切换仅限获批部署)前，邮件默认沿用下面的兼容流程。

```
分时段预抓取（cron 每 3 小时：--crawl）——各源内容实时并入候选池 data/pool.json
  → 每天 8:45 定时任务（--send）：
      补抓一轮最新 → 合并候选池 → 按 `fetch.window_hours`（默认 48 小时）过滤 + 7 天滚动去重
      → AI 策展（挑选最有价值的条目、英文翻译成中文、每条 45 字内摘要、生成今日导读）
      → 渲染 600px 内联样式 HTML 邮件 → QQ 邮箱 SMTP 发送（9:00 前送达）
      → 标记已推送、清空候选池
```

候选池的意义：白天各时段的新闻都不会漏；单次抓取失败只少一轮补充，不影响当天发送；
9 点的任务不再依赖抓取结果，策展 + 发送几秒内完成。

单源失败只记警告不影响整体；未配置 AI key 时自动降级为按来源权重挑选（此时英文标题不翻译）。

## 快速开始

```bash
python -m venv venv
venv/bin/pip install -r requirements.txt      # Windows: venv\Scripts\pip install -r requirements.txt
```

编辑 `config.yaml`，需要填两处：

| 配置项 | 说明 |
|---|---|
| `email.smtp.password` | QQ 邮箱 **SMTP 授权码**（不是 QQ 密码），获取方式见下 |
| `llm.api_key` | 智谱/DeepSeek 等 OpenAI 兼容接口的 key，留空则降级运行 |

> **推荐做法**：不要直接改 `config.yaml`，而是 `cp config.local.example.yaml config.local.yaml`，
> 把私密值填进 `config.local.yaml`。该文件已被 gitignore，既不会提交、也不会被 `git pull` 覆盖，
> 只填需要覆盖的字段即可，其余自动沿用 `config.yaml`。

本地验证：

```bash
python main.py --crawl        # 抓取一轮并入候选池
python main.py --preview      # 从候选池策展，生成 preview/preview.html（浏览器打开看效果，不发邮件）
python main.py --send-test    # 真实发送一封（验证 SMTP 配置），不记录去重、不清池
python main.py --send-if-needed  # 仅当今天尚未发送时执行发送（补偿 cron 用）
python main.py --weekly       # 汇总近 7 天存档，生成一周综述邮件（可选，见下）
python main.py --status       # 查看运行状态：上次发送、池规模、去重库、存档、报错
python main.py --dry-run      # 只抓取，打印各源统计，不写任何状态
python main.py --send         # 正式流程：补抓 → 策展 → 发送 → 去重记录（裸跑 python main.py 等价）
```

## QQ 邮箱授权码获取

QQ 邮箱网页版 → 设置 → 账号 → 开启「POP3/IMAP/SMTP 服务」→ 按提示发送短信 → 生成 16 位授权码 → 填入 `config.yaml` 的 `email.smtp.password`。

## 部署到服务器（Linux + crontab）

```bash
# 1. 上传项目到服务器，例如 /opt/day60sMsg
# 2. 安装
cd /opt/day60sMsg
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python main.py --preview   # 确认能跑通
```

`crontab -e` 添加（8:45 开始策展，**9:00 准点送达**，含失败补偿）：

```cron
CRON_TZ=Asia/Shanghai
0 */3 * * *    cd /opt/day60sMsg && ./venv/bin/python main.py --crawl          >> /dev/null 2>> logs/cron.err
45 8 * * *     cd /opt/day60sMsg && ./venv/bin/python main.py --send           >> /dev/null 2>> logs/cron.err
55 8 * * *     cd /opt/day60sMsg && ./venv/bin/python main.py --send-if-needed >> /dev/null 2>> logs/cron.err
06 9 * * *     cd /opt/day60sMsg && ./venv/bin/python main.py --send-if-needed >> /dev/null 2>> logs/cron.err
15 9 * * *     cd /opt/day60sMsg && ./venv/bin/python main.py --send-if-needed >> /dev/null 2>> logs/cron.err
```

- 第一行：每 3 小时抓取一轮入候选池（可自行加密到每小时，开销极小）
- 第二行：8:45 开始补抓与 AI 策展（给重试留足时间），完成后**等到 9:00 准点发出**（`email.send_at` 可改）
- 第三、四、五行：补偿发送——只有当天尚未成功发送时才会执行（8:45 任务意外失败时自动补救）
- 日志：完整运行日志在 `logs/YYYYMM.log`，`logs/cron.err` 只有报错堆栈
- **失败告警**：正式发送失败时，程序会给自己发一封告警邮件（每天最多一封）
- 运行锁：30 分钟 TTL，防止 cron 重叠；异常退出的锁会自动过期

> ⚠️ **时区是硬前提**：很多 cron 实现（如 Ubuntu 的 vixie-cron）**不支持 `CRON_TZ`**，
> 会直接按系统时区解释时间。因此必须先设系统时区，否则发送时刻会整体偏移（例如系统为
> UTC 时，`45 8 * * *` 实际在北京时间 16:45 触发）：
>
> ```bash
> sudo timedatectl set-timezone Asia/Shanghai && sudo systemctl restart cron
> ```
>
> 程序每次运行都会自检时区，不一致时会在日志里报错并在 `--status` 显示 ❌。

## 服务器迁移检查清单

换服务器后按此清单逐项确认（漏项会导致时间偏移或直接不发）：

1. `sudo timedatectl set-timezone Asia/Shanghai && sudo systemctl restart cron`
2. 迁移 `config.local.yaml`（含 SMTP 授权码与 LLM key），并 `chmod 600`
3. 重建 venv：`python3 -m venv venv && ./venv/bin/pip install -r requirements.txt`
4. 安装 crontab（见上），再用 `crontab -l` 核对
5. 验证：`./venv/bin/python main.py --status`，确认「系统时区」行为 ✅、今日已发送状态正确
6. 手动发一封：`./venv/bin/python main.py --send-test`

## 接入 X（Twitter）动向（可选）

X 官方 API 每月 200 美元起，直接爬取需要登录态且容易封号。免费方案是**自建 RSSHub**，
把自己 X 账号的登录凭证转成 RSS（需 Node.js 22+，内存约需 150–250MB）：

```bash
# 1. 获取 auth_token：浏览器登录 x.com → F12 → Application → Cookies → 复制 auth_token 的值
# 2. 在服务器上跑一个 RSSHub
docker run -d --name rsshub -p 1200:1200 \
  -e TWITTER_AUTH_TOKEN=<你的auth_token> diygod/rsshub

# 3. config.yaml 中把 X·OpenAI 等源的 enabled 改为 true
```

RSSHub 输出就是标准 RSS，本程序无需任何改动。注意：用自己账号的 cookie 做自动化抓取
存在被风控的风险，建议使用小号。想追踪其他账号，复制一个 source 条目改用户名即可。

## 策展质量的精修机制

- **近重复折叠**：标题相似（共同长前缀或相似度 ≥0.72）的候选只保留发布最新的一条进提示词，同一事件的多源报道不再重复消耗注意力
- **跨版块防重**：提示词与结果回映射双层防护，同一事件不会在两个版块出现两次
- **跨天主题去重**：去重库同时记录条目 id 与主题标题（各留 7 天），近 2 天推送过的主题不再入选
- **续报标注**：提示词会带上近 2 天已推送主题，重大新进展可入选并自动标注[续报]
- **兴趣权重**：`config.yaml` 的 `interests: ["人工智能", "芯片"]`，同等重要性下 AI 优先挑选相关条目

## 头条推送（可选）

策展发送成功后，把最重要 N 条推到手机（`config.yaml` 的 `push` 段）：

```yaml
push:
  enabled: true
  top_n: 5
  channels:
    ntfy:                                  # 推荐：无需注册，手机装 ntfy App 订阅同名主题
      url: https://ntfy.sh/起一个别人猜不到的私有主题名
    # bark:                                # iOS Bark
    #   url: https://api.day.app/你的BarkKey
    # telegram:
    #   bot_token: "123456:ABC"
    #   chat_id: "你的chat_id"
```

推送尽力而为：任何渠道失败只记日志，不影响邮件。

## 周报（可选）

`python main.py --weekly` 会读取近 7 天的每日存档（`data/archive/`），由 AI 提炼 3~5 条本周主线发送综述邮件。想自动化可在 crontab 加一行（周日晚 20:30）：

```cron
30 20 * * 0    cd /opt/day60sMsg && ./venv/bin/python main.py --weekly >> /dev/null 2>> logs/cron.err
```

## 每日存档与自产订阅

每次正式发送后自动写 `data/archive/YYYY-MM-DD.html`（当天邮件）与 `data/feed.xml`（Atom 订阅），`data/archive/index.html` 是全部往期的索引。

## 调整内容

- **版块条数**：`config.yaml` 的 `budget`（当前国际 10 / 国内 10 / AI前沿 10，共 30 条）
- **输出长度**：`llm.max_tokens`（可选，防止部分模型默认输出过小导致 JSON 截断）
- **增删数据源**：`sources` 下增删条目；三种类型：
  - `rss` —— 任意 RSS/Atom
  - `60s` —— 每天60秒读懂世界聚合接口
  - `gnews` —— Google News 关键词检索（`query` 字段填主题或机构名，如 `Anthropic`）
- **AI 供应商**：任何 OpenAI 兼容接口均可，改 `llm.base_url` / `model`
- **挑选项规则**：`llm.py` 顶部的 `SYSTEM_PROMPT`（编辑价值判断标准）

## AI 前沿版块的数据来源

该版块由三类源混合构成（共 12 个，见 `config.yaml`）：

- **机构一手信息**：OpenAI 官方博客、Google DeepMind、Hugging Face 的官方 RSS
- **主题检索**：`gnews` 类型按主题检索全球报道——`Anthropic`、`artificial intelligence`、
  `AI regulation`。用于覆盖没有可用官方 RSS 的机构（如 Anthropic）与监管动态
- **媒体解读**：TechCrunch AI、The Verge AI、The Decoder、Simon Willison、量子位、MIT Tech Review

`gnews` 类型会自动剥离标题的 `- 媒体名` 后缀，并以真实媒体名作为来源显示；
每条候选受 `fetch.max_per_source` 限制（默认 8），避免主题检索条目过多而淹没其他版块。

要调整追踪方向，在 `config.yaml` 的 AI 前沿版块增删条目即可——复制一条 `gnews` 源改
`query`（如 `Anthropic`、`AI chips`、`open source LLM`），或加一个 AI 媒体的 `rss` 源。

## 扩源试运行：从 60 秒速览到分层简报

```bash
python main.py --preview-trial
python main.py --trial-replay preview/trial/<本次目录>/snapshot.json
python main.py --trial-history
python -m unittest discover -v
```

新来源维护在 `config.yaml` 的 `trial.sources_extra`，只在试运行启用。优先覆盖国内政策、全国宏观统计、财经和产业报道，再补国际货币政策、能源、气候与科学。优先使用发布方公开 RSS/Atom；国务院政策使用官网公开 JSON，第一财经和中国人民银行使用官网公开新闻列表。第一财经只保留列表中已有的摘要，文章未提供绝对日期时按首次观测判断新鲜度；央行列表提供发布日期而无摘要，不单独作为深读材料。`60s` 在事件排序中只作线索，主源失败或空返回时才抓镜像。试运行无需登录，不抓取全文。

每轮只写 `preview/trial/`，不会写正式候选池、去重库或发送状态，也不会发邮件。打开本次目录中的：

| 产物 | 用途 |
|---|---|
| `baseline.html` | 现有信源，按旧式权重和每源上限选取 |
| `expanded.html` | 加入新信源，其他规则相同，观察扩源本身的增益 |
| `layered.html` | 扩源后先合并事件再分配名额，输出速览、来源深读和其他进展 |
| `report.json` | 按源记录成功、无条目、失败、备用待命、新鲜条数、原文链接和摘要数量，以及逐条选择结果 |
| `snapshot.json` | 保存筛选前候选和对照参数，离线回放不访问新闻源 |

试验对照不使用正式发送历史，不等于完全重现线上日报。无日期候选不会伪装成已知发布日期，连续轮次按首次观测纳入时间窗。目前只识别链接、近似标题和可比摘要中出现的新数值，不能可靠辨认所有跨语言重复或定性进展。深读默认展示可追溯的来源摘要；加 `--trial-with-llm` 才将入选材料发给配置的模型，输出区分事实、判断与待观察，引用编号会校验，但仍需人工判断事实是否受材料支持。

`--trial-history` 只读取最近 7 个北京时间自然日内的实抓快照，不访问网络、不调用模型，也不把离线回放算作新样本。它显示实际覆盖的天数、逐轮候选与摘要证据的变化，以及各源抓取成功、失败、空结果、备用和未参与的次数。建议在部署环境连续试跑一周，抽查重要事件有没有漏、选中条目能不能点回原文、材料是否提供了标题之外的信息。

## 机会（可选）

「机会」帮助读者从政策、价格、平台规则、工具或需求的变化里发现商业线索，每期最多两条：**消息**交代有出处的事实，**机会**说明谁可能付费、能卖什么，**初判**简述为什么可能做得通及最大的未知。不需要已有招标、订单或付费验证，也不附执行计划。日报默认不展示（`opportunities.enabled: false`）。先确保已有实抓快照（可单独运行 `--preview-trial` 生成）和有效的 `llm.api_key`，再运行：

```bash
python main.py --prepare-opportunities --preview            # 调用模型，只写 preview/opportunities.html
python main.py --prepare-opportunities                      # 验证模型结果并写入缓存
```

准备命令只读取本地快照，不会抓取新闻、发信或改动正式发送状态；唯一网络访问是调用配置的模型。默认选用 `preview/trial/` 下最近的实抓快照，不选 `replay-*` 目录；可用 `--opportunity-snapshot PATH` 指定本地快照。准备命令不能和发送等运行模式组合，且不会替你开启日报展示。

人工审核建议和引文后，在 `config.local.yaml` 将 `opportunities.enabled` 改为 `true`，再用 `--preview` 检查日报版式。`opportunities.cache_path` 默认是项目目录下的 `data/opportunities.json`；`max_age_hours` 默认 36 小时，可设得更短；`max_items` 默认 2 条，可设得更少。正式发送还要求缓存是北京时间当天生成的。缺少有效缓存时，简报不显示该版块。旧版机会实验缓存（v1）不兼容，将自动跳过；升级后运行 `--prepare-opportunities` 生成新缓存。

日报预览、正式发送和 `--send-test` 只读缓存；不会在发送时另行生成机会。「机会」位于新闻之后、页脚之前，显示在 HTML、纯文本及正式邮件的 HTML 存档中，并附上证据编号、引文及原文链接。结构化 JSON 存档、Atom、手机推送和新闻去重均不包含机会线索。

## 目录结构

```
main.py            命令行入口：参数解析与调度（薄壳）
config.py          配置加载（config.yaml + config.local.yaml 私密叠加）
pipeline.py        执行编排：抓取、策展、日发送流水线、周报、状态
sources.py         多源抓取、归一化、时间窗过滤
pool.py            候选池：分时段累积、去重、过期清理
llm.py             AI 策展（挑选/翻译/摘要）+ 重试/故障转移 + 降级
email_builder.py   HTML/纯文本邮件渲染（全内联样式）
sender.py          SMTP 发送（重试）与告警邮件
push.py            ntfy/Bark/Telegram 头条推送
archive.py         每日存档（html+json）、索引页、Atom 订阅
store.py           去重库（条目 id + 主题标题，滚动 7 天）
state.py           运行锁、今日已发/告警标记
alerting.py        失败告警（读日志尾部发邮件，每日最多一封）
config.yaml        全部配置（可提交）
config.local.yaml  私密配置覆盖（自动生成，已 gitignore）
logs/              按月滚动日志（cron.err 只装堆栈）
preview/           --preview 输出
```

## 共享资讯库与网页

「日和」展示 `news_sources.yaml` 中公开信源的全部已收录资讯。共享模式下，邮件也从同一个库取得候选；网页不读取日报或周报归档，也不受邮件条数和日期窗口限制。现有试采实抓快照可以回填；来源列表只提供有限历史，未抓到的条目无法保证补齐。网页可按标题、来源、主题和日期检索整库，分页不限制总收录量。日期以北京时间为准；没有发布时间时使用首次发现日期。

```bash
python news_feed.py backfill preview/trial  # 可选：导入已有实抓快照，跳过回放
python news_feed.py collect                 # 独立抓取一轮，不调用模型或发信
python news_feed.py serve --port 8766       # 浏览器打开 http://127.0.0.1:8766/
```

本地默认使用 `data/news/catalog.sqlite3` 作为共享资讯库；邮件的发送凭据、去重记录和归档仍单独保存。网页只公开标题、来源、主题、日期和审核范围内的外链，不展示策展摘录、原始快照或上游全文。采集失败不删除往期条目。三个只读接口 `/api/items`、`/api/sources` 和 `/api/events` 由同源服务提供；预览服务只监听本机，不应直接绑定公网。

搜索、来源、主题和日期都通过「应用筛选」统一生效。可把已应用的关键词、来源和主题保存为当前浏览器的关注，不上传。列表可按发布时间或首次收录时间排序，日期范围跟随所选时间；「仅看新增」按上次成功查看或手动设置的时间筛选。已知发布时间比首次收录早至少 7 天时标为补录。

采集会记录各来源每轮状态、新增量、耗时和脱敏错误类别；来源页显示最近 5 轮。旧库启动时自动补齐表和索引，不清空资讯；历史快照回填不会生成逐轮诊断记录。

网站的「每天60秒」主备源任一返回 HTTP 429 时，按上游 `Retry-After` 暂停这组来源；响应未给出有效重试时间时暂停 6 小时。截止时间保存在网站库中，重启后仍生效，来源页显示「限流暂停」。这不会删除历史条目、阻塞其他信源或改变默认的邮件独立抓取流程。

### 事件索引

```bash
python news_feed.py reindex-events    # 从现有资讯原子重建派生事件索引
```

事件索引只用可核验的案号、标题和原文链接，不做相似度推断：

1. **正式案号**：仅信任注册表中指定发号机构的官方来源，按「发号机构＋规范案号」归组。至少需要两份不同的官方文书；案件概览、聚合链接和普通发布文号不计入。
2. **产品与产地**：仅在「贸易救济」「跨境贸易规则」主题下，标题形如 `产品 From 国家: 事项` 的公告按产品和产地聚类。这是主题关联，不保证属于同一案件；反倾销和反补贴仍可能是两个案卷。
3. **同日同名**：同主题下，不同发布方在同一公布日发布的同名高辨识度报道，需有各自的原文链接。多家发布同名稿件不等于独立调查；聚合链接不作为互证。这一类只留在索引里，网站不展示。

- **英国 TRA**：每轮优先查看最多 4 个近期更新或关闭案件，再按小时轮换最多 4 个其余案件；只收录发布方为 TRA 的公开文书，不下载附件。
- **欧盟 TRON**：案件概览保留独立复审案号，不算文书节点。公报信源优先检查最多 4 个最新在审案件、按小时轮换最多 4 个其他在审案件，并检查明确配置的历史案件（当前为 `AS689`）。若有过去 30 天收录过、但已不在当前在审列表的案件，从优先名额中挪出最多 2 个做轮换回访，补查可能晚发布的公报；不把退出列表当作结案。收录 EUR-Lex 公报的各语种原文链接，时间线按公报号去重，不下载正文或附件。
- **商务部**：通常只查主站当年列表，北京时间 1 月 1 至 7 日同时查上一年度。公告文号不作案号。

多页来源遇到部分请求失败时保留已经采到的结果，来源页显示「部分成功」；最近成功时间只记录所有选定页面都处理成功的轮次。不承诺覆盖全部历史。资讯库的关键词搜索也支持正式案号，例如 `AD0087` 或 `AS689`。

`collect` 和 `backfill` 入库后自动重建索引，重建失败只记录类别、不影响已入库的资讯；也可以手动运行上面的命令。应用的只读接口 `/api/events` 和 `/api/events?id=…` 在索引未建立、或信源配置变更后尚未重建时返回空列表，未知编号返回 404。

接口只公开案号进展和产品与产地聚类，同日同名事件在列表里不返回，按编号取详情也是 404；加 `kind=case` 或 `kind=remedy` 可只取一组。事件标题取其中最新一份文书，列表按最近进展排序。网页的「事件」分区把两组分开呈现，展开一个事件可按时间查看全部文书，最新在前。

### 常规网站发布与回滚（Linux，不切换邮件）

[`deploy/news/`](deploy/news/) 提供 API 服务、采集服务、采集定时器、每日数据库备份的服务与定时器，以及 Nginx 站点样例。安装前按实际主机核对服务账户、域名、证书和路径。样例使用独立的 `day60s-news` 账户、代码目录 `/opt/day60s-news/app`、虚拟环境 `/opt/day60s-news/venv` 和数据库 `/var/lib/day60s-news/catalog.sqlite3`；API 监听 `127.0.0.1:18766`，Nginx 只转发 `/api/items`、`/api/sources` 和 `/api/events`。

以下步骤仅发布网站：不要动邮件的 `/opt/day60sMsg`、crontab、配置或数据，也不要运行 `main.py` 的发送命令。采集单元样例包含联合切换用的导出和额外时间点；**尚未切换的纯网站部署**请保留现有小时采集有效配置，或在拟安装的样例中去掉 `--export-digest` 及其路径、`08:35` 的 `OnCalendar`，并仅保留 `StateDirectory=day60s-news`。不要设置邮件的 `catalog.candidates_path` 或添加交接 ACL。已获批且启用联合模式的站点升级时，保留已经验证的交接设置；不要借常规发布改动邮件模式。

默认发布检查无需 Nginx：它先核对 `deploy/news/` 里的每个服务样例都以独立账户运行并隔离邮件实例，再用临时数据库走一遍旧库升级、回填、采集、事件索引和备份恢复，全程不使用生产数据。Linux 上有 `nginx` 和 `openssl` 时，可另跑 `python -B check_news_release.py --nginx`，用临时证书、临时数据库和回环端口验证站点样例。GitHub Actions 配置了这项检查；它不替代目标主机上的 `nginx -t` 和服务权限核对。

网页按内容版本引用脚本和样式（`app.js?v=…`、`styles.css?v=…`）。CDN 可以让浏览器把这两个文件缓存数小时，而网页本身每次都会重新校验，地址不变就会出现「新网页配旧脚本」。改动 `web/app.js` 或 `web/styles.css` 后运行 `python check_news_release.py --stamp-assets`，并把 `web/index.html` 一并提交；发布检查会拒绝与内容不符的版本号。网页字体样式表以非阻塞方式加载，连不上字体服务时页面先用系统字体显示，不白屏等待；发布检查同样会拦住改回阻塞写法的改动。

**发布**

1. 在候选版本根目录，用网站候选虚拟环境运行 `python check_news_release.py`；通过后再安排发布。在切换前记下当前发布版本，保留可恢复的旧代码（含 `web/`）、`news_sources.yaml`、实际启用的 systemd/Nginx 配置和旧虚拟环境。候选依赖装到独立虚拟环境，不原地升级旧环境；保留虚拟环境原有路径，以免其中的脚本入口失效。
2. 执行 `sudo systemctl stop day60s-news-collect.timer` 暂停新的定时采集；用 `systemctl status day60s-news-collect.service` 查看当前轮次，若仍在运行就等它自然退出，不要停止采集服务或手动启动新轮次。确认退出后再备份和切换。
3. 用 SQLite 的备份命令生成一致快照（包含已提交的 WAL 内容），不要直接复制正在使用的 `.sqlite3` 主文件。以下示例需要 `sqlite3` 命令行工具；备份目录应妥善保存，不放在网站目录下。只有备份成功且完整性检查返回 `ok` 才继续。

   ```bash
   backup_dir=$(mktemp -d "$HOME/day60s-news-backup.XXXXXX")
   sudo sqlite3 -readonly /var/lib/day60s-news/catalog.sqlite3 ".backup '$backup_dir/catalog.sqlite3'"
   sudo sqlite3 -readonly "$backup_dir/catalog.sqlite3" 'PRAGMA integrity_check;'
   ```

   主机没有 `sqlite3` 命令行时，用已安装版本的 `backup` 子命令，它完成同样的备份和完整性检查；输出中 `"integrity": "ok"` 且退出码为 0 才继续：

   ```bash
   backup_dir=$(mktemp -d "$HOME/day60s-news-backup.XXXXXX")
   sudo /opt/day60s-news/venv/bin/python -B /opt/day60s-news/app/news_feed.py \
       --db /var/lib/day60s-news/catalog.sqlite3 backup --dest "$backup_dir" --keep 7
   ```

4. 切换网站代码、配置和虚拟环境。若更改了 systemd 单元，执行 `sudo systemctl daemon-reload`；若更改了 Nginx 配置，先执行 `sudo nginx -t`，通过后再重载 Nginx。重启 `day60s-news-api.service`，检查服务日志、本机 `/api/items` 和 `/api/sources`，并通过 HTTPS 确认首页、筛选和三个公开接口正常。验证通过后执行 `sudo systemctl start day60s-news-collect.timer` 恢复采集；`Persistent=true` 可能立即补跑一次，检查下一轮采集日志。

**回滚**

1. 保持采集定时器停止（若已恢复，先暂停并等待采集自然退出）。恢复上一版代码、信源配置、systemd/Nginx 配置和虚拟环境，按发布步骤重新加载变更的配置。旧版若兼容现有数据库，保留现库，不丢弃发布后的收录。
2. 若旧版不兼容现库或数据库已损坏，先停止网站 API 并确认采集及其他数据库进程均已退出。把现库及已有的 `-wal`、`-shm` 文件一起移到安全位置，避免旧日志混入恢复库；从发布前快照恢复到原路径，并恢复 `day60s-news:day60s-news` 的所有权和原文件权限。快照之后新增的数据不会出现在恢复库里。
3. 启动或重启网站 API，复查日志、首页和公开接口；通过后再恢复采集定时器。

**定期备份**

`day60s-news-backup.timer` 每天 03:40（Asia/Shanghai，随机延迟不超过 15 分钟）运行一次 `news_feed.py backup --dest /var/lib/day60s-news-backup --keep 7`。样例里的 `--db` 已指向网站库。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now day60s-news-backup.timer
sudo systemctl start day60s-news-backup.service   # 立即生成第一份快照
sudo journalctl -u day60s-news-backup.service -n 5 --no-pager
```

每份快照命名为 `catalog-YYYYMMDD-HHMMSS.sqlite3`，包含已提交的 WAL 内容，完整性检查通过后才落为正式文件；默认保留最近 7 份，只清理符合这个命名的旧快照。快照与网站库在同一块磁盘上，放在网站目录之外，能应付误操作、损坏和失败的升级，不能应付磁盘故障；需要异地留存时，把 `/var/lib/day60s-news-backup` 里的文件复制到别处。手动备份可随时执行：

```bash
sudo /opt/day60s-news/venv/bin/python -B /opt/day60s-news/app/news_feed.py \
    --db /var/lib/day60s-news/catalog.sqlite3 backup --dest <目录> --keep 7
```

`--db` 要显式指向网站库；省略时使用代码目录下的本地库，找不到文件会直接失败，不会新建。从快照恢复按上面「回滚」的第 2、3 步执行，把选定的快照文件复制回原路径。

### 网站与邮件联合切换（仅限获批部署）

公共新闻只有一个权威库：`/var/lib/day60s-news/catalog.sqlite3`。网站继续从该库查询；邮件不直接打开 SQLite，只读 `/var/lib/day60s-news-handoff/candidates.json`，这是从库生成、可丢弃和重建的私有候选导出，不是第二个库、邮件状态或公开 API。不要放进网站根目录，也不要让 Nginx 提供下载。此节是获批联合部署的操作指引，不表示已经切换或验证生产环境。

**采集、恢复与权限**

采集样例的 `news_feed.py --db /var/lib/day60s-news/catalog.sqlite3 collect --export-digest /var/lib/day60s-news-handoff/candidates.json` 原子替换候选文件，文件模式为 `0640`。`StateDirectory=day60s-news day60s-news-handoff` 由 systemd 在服务启动前以 `0750` 准备独立的数据库目录与交接目录。定时器保留小时运行，另在北京时间（`Asia/Shanghai`）08:35 触发同一个 oneshot 服务；服务已在运行时，systemd 不会并行启动第二个实例。不要另设 cron/服务或直接运行第二个 `collect`；`Persistent=true` 可能在主机恢复后补跑，不保证 08:35 那轮一定在发信前成功。安装前在支持的 Linux 主机核对实际单元和时间表达式：

```bash
systemd-analyze verify deploy/news/day60s-news-collect.service deploy/news/day60s-news-collect.timer
systemd-analyze calendar '*-*-* 08:35:00 Asia/Shanghai'
```

首次准备交接时，先保持邮件路径未设置，让采集服务启动以创建目录。在设置下述 ACL 后重新发布。文件缺失或导出失败时，可先暂停定时器并等采集自然退出，再以采集账户重建。此命令只从现有库导出，不重新抓取或发信；重新导出也不能补齐漏采的新闻。验证文件和权限后再恢复定时器。

```bash
sudo -u day60s-news -- /opt/day60s-news/venv/bin/python -B /opt/day60s-news/app/news_feed.py \
  --db /var/lib/day60s-news/catalog.sqlite3 export-digest /var/lib/day60s-news-handoff/candidates.json
```

用已确认的实际邮件 cron 账户替换示例变量 `mail_user`（须与采集账户隔离、没有数据库组权限）。仅给它交接目录的穿越权和候选文件读权，不给目录写权、数据库或备份访问权；不要将其加入 `day60s-news` 组，也不要放宽模式或给其他用户开放。

推荐用 POSIX ACL 控制交接访问（`setfacl`/`getfacl` 来自 `acl` 包；主机未装时先 `sudo apt-get install acl`，装不上就用下述回退方案）。仅给当前文件设置 ACL 无效：原子替换会换 inode。应在交接目录设命名用户的默认 ACL，令同目录新建的临时文件继承；临时文件创建为 `0600` 时 ACL mask 可能暂时屏蔽命名用户，最终 `0640` 的 mode/ACL mask 必须实际恢复读权。不要假定所有文件系统或发布方式都保留默认 ACL。

```bash
mail_user=REPLACE_WITH_ACTUAL_MAIL_CRON_USER
handoff=/var/lib/day60s-news-handoff
sudo setfacl -m "u:$mail_user:--x,d:u::rwx,d:u:$mail_user:r--,d:g::---,d:m::r--,d:o::---" "$handoff"
# 在设置 ACL 后至少发布两次；每次都重复下面的检查。
sudo getfacl -p "$handoff" "$handoff/candidates.json"
stat -c '%a %U:%G' "$handoff" "$handoff/candidates.json"
sudo -u "$mail_user" -- test -r "$handoff/candidates.json"
sudo -u "$mail_user" -- test ! -w "$handoff/candidates.json"
sudo -u "$mail_user" -- test ! -w "$handoff"
sudo -u "$mail_user" -- test ! -x /var/lib/day60s-news
```

确认目录仍是 `0750`、新文件仍是 `0640`，且邮件账户在定时任务的实际运行环境也只能读交接文件。默认 ACL 不生效、ACL mask 吞掉读权或访问边界核对失败时，保持邮件独立模式；不要靠每次发布后手工补 ACL 或放宽数据库权限。

主机无法安装 `acl` 时的回退：把邮件账户加入 `day60s-news` 组并依赖目录 `0750`/文件 `0640` 的组权限——这要求交接目录与候选文件的属组就是 `day60s-news`（systemd `StateDirectory` 默认如此）。该方案比命名用户 ACL 粗：组内所有成员都能读候选，因此仅当邮件账户是该组唯一的其他成员时才可接受；`test -r`/`test ! -w` 等边界核对同样要先通过。两个方案都不满足时，保持邮件独立模式，不要临时放宽目录或数据库权限。

**影子验证与切换条件**

1. 在隔离的测试目录、临时库和独立邮件状态下先试跑。用相同时间窗和同一份既有发送历史的副本，以路径未设置的旧模式为基准，分别用 `--dry-run` 看候选、用 `--preview` 对比策展；从 `--no-llm` 开始，确保对比阶段无 SMTP 连接。不要用 `--send-test`（真实发信）、发送、补偿发送或周报命令。旧模式预览会补抓并写候选池，不要用正式池来试。
2. 逐源核对批准的公开信源，至少覆盖 **BBC World、OpenAI 官方博客、Al Jazeera**：在目标运行环境检查来源登记、抓取状态、近期条目与可用原文链接，且符合邮件资格的候选确实进入导出。检查漏项、重复、发布时间、来源/版块、失败或空回包以及近期开窗时的候选质量；低频源当天没发稿不等于抓取失败，但不能用旧回填或成功退出代替实抓验证。仅使用获批公开信源；认证源、私有 RSSHub/X、内网地址、Cookie/令牌和私有配置默认不纳入共享库或导出。若邮件依赖未获批私源，先明确缺口，不要自动迁移或假称等价。The Guardian World 因部署主机被上游持续 403 已移出清单（见 `news_sources.yaml` 注释）；在主机实测可用前不要加回，也不要让它的失败阻塞切换评估。
3. 保留邮件实例的有效策展配置（含 `fetch.window_hours`、`fetch.max_per_source`、来源启用/权重、`budget`、`interests`、模型与降级设置），不要用网站源配置或仓库默认值覆盖邮件现有定制。核对邮件实例、虚拟环境、工作目录、投递与补偿时刻、收件人、去重、已发标记、存档、Atom、推送和机会缓存继续使用原有路径与设置；切换的是候选输入，不是邮件运行目录或发送状态。
4. 获批后，必须在 08:45 北京时间主邮件任务（或实际配置的更早触发时刻）前确认 08:35 采集已退出、交接可读且有足够新鲜的有效候选，并已通过上述对照。协调暂停旧的 `--crawl` cron，确保旧任务已退出；保留既有正式发送与补偿调度，不要并跑两套发信。在邮件实例的本地覆盖显式设置下项；默认不设置。不要把它写入网站配置或当作常规网站发布的一步。

   ```yaml
   catalog:
     candidates_path: /var/lib/day60s-news-handoff/candidates.json
   ```

**截止与回滚**

到发信前的截止时间仍缺文件、不可读、无效、过旧、无有效候选或未通过覆盖/权限核对，就不要切换；若已启用，应在下一次计划发送或补偿前处理，不要指望配置了路径后自动切回旧抓取。可在时间允许时修复并复验，否则取消 `catalog.candidates_path`（确认合并后的有效配置确实未设置），恢复旧 `--crawl` cron，沿用旧池并恢复独立补抓。先用原邮件实例的 `--status` 核对当天是否已发；若已经发送，不清标记、不手动重发。不要让补偿任务与人工发送重叠。

切换前保留旧池 `data/pool.json`、有效配置和 crontab 的受保护副本；切换和回滚时均保留当前的 `data/seen.json`、`data/last_sent.json`、发送/告警状态及存档，不用旧备份覆盖最新发送记录。旧池在停爬期间可能已过期，只按原有时间窗用可用部分并补抓，不把候选导出回灌旧池。邮件回滚不需要恢复、复制或删除网站库；确认无消费者后才可移除交接 ACL、额外触发与导出配置，候选文件可删除。网站库的备份和回滚仍按上节执行；若网站要回退到不支持交接导出的版本，先让邮件回到独立模式。

## 更新已部署的实例

同一台主机跑着网站（`/opt/day60s-news`）与邮件（`/opt/day60sMsg`）两个实例。提交推送后，在本机仓库根目录一条命令同时部署两侧：

```bash
./deploy/deploy_both.sh            # 部署当前 HEAD（须已推送）
./deploy/deploy_both.sh <COMMIT>   # 部署指定提交
```

脚本会依次：本地验收（126 单测 + 发布检查）→ LF 打包上传 → 服务器暂存目录跑发布检查 → 停采集定时器并确认邮件发送进程空闲 → 两侧一致性备份（网站库快照与回滚点记在服务器 `~/.day60s-last-deploy-backup`、`~/.day60s-mail-prev-commit`）→ 切换两侧代码与 systemd 单元 → 公网接口与邮件侧测试验证 → 清理。任何一步失败即中止，已完成的备份可用于回滚（脚本末尾打印回滚命令）。密钥与 `config.local.yaml` 不参与复制。

只更新邮件实例（如服务器上手动拉取）：

```bash
cd /opt/day60sMsg && git pull && ./venv/bin/pip install -q -r requirements.txt
```

`config.local.yaml` 不在版本控制内，`git pull` 不会影响其中的授权码。

## 常见问题

- **邮件进了垃圾箱**：第一次去垃圾箱里点「这不是垃圾邮件」，之后即恢复正常
- **某天没收到**：看 `logs/YYYYMM.log` 和 cron.log；候选池为空且补抓也失败时程序不会发空邮件，退出码 1
- **中英文混杂**：降级模式（无 AI key）下国际源保留英文原文，配好 key 即自动翻译
- **想再发一次当天内容**：正式发送会去重并清池，重发用 `--send-test`
- **抓取频率**：默认每 3 小时一轮；想更密集可改成每小时（`0 * * * *`）

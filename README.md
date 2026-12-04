# day60sMsg · 每日要闻速览

每天早上 9 点自动抓取全球新闻，**AI 挑选最有价值的信息**，生成一封 60 秒能读完的简报邮件发送到 QQ 邮箱。邮件分为「国际要闻 / 国内动态 / 科技·大佬动向」三个版块，每条只有一句浓缩摘要。

## 工作流程

```
分时段预抓取（cron 每 3 小时：--crawl）——各源内容实时并入候选池 data/pool.json
  → 每天 8:45 定时任务（--send）：
      补抓一轮最新 → 合并候选池 → 24 小时窗口过滤 + 7 天滚动去重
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

## 信息网页（独立资讯库）

「日和」直接收录 `news_sources.yaml` 中的公开信源，不读取日报或周报归档，也不受邮件条数和日期窗口限制。现有试采实抓快照可以回填；来源列表只提供有限历史，未抓到的条目无法保证补齐。网页可按标题、来源、主题和日期检索整库，分页不限制总收录量。日期以北京时间为准；没有发布时间时使用首次发现日期。

```bash
python news_feed.py backfill preview/trial  # 可选：导入已有实抓快照，跳过回放
python news_feed.py collect                 # 独立抓取一轮，不调用模型或发信
python news_feed.py serve --port 8766       # 浏览器打开 http://127.0.0.1:8766/
```

网站默认使用 `data/news/catalog.sqlite3`，与邮件数据分离。当前公开字段为标题、来源、主题、日期和审核范围内的外链，不展示上游全文或原始快照。采集失败不删除往期条目。两个只读接口 `/api/items` 和 `/api/sources` 由同源服务提供；预览服务只监听本机，不应直接绑定公网。

搜索、来源、主题和日期都通过「应用筛选」统一生效。可把已应用的关键词、来源和主题保存为当前浏览器的关注，不上传。列表可按发布时间或首次收录时间排序，日期范围跟随所选时间；「仅看新增」按上次成功查看或手动设置的时间筛选。已知发布时间比首次收录早至少 7 天时标为补录。

采集会记录各来源每轮状态、新增量、耗时和脱敏错误类别；来源页显示最近 5 轮。旧库启动时自动补齐表和索引，不清空资讯；历史快照回填不会生成逐轮诊断记录。

### 事件索引（暂未上线入口）

```bash
python news_feed.py reindex-events    # 从现有资讯原子重建派生事件索引
```

事件索引只认三类硬证据，全部直接取自标题与官方公告结构，不做相似度推断：

1. **案号**：官方标题中明确标注的案号或调查编号，同一主题内同号视为同一案件。
2. **产品与产地**：仅在「贸易救济」「跨境贸易规则」两个主题下，标题形如 `产品 From 国家: 事项` 的官方公告按产品＋国家归组。同一案卷的不同公告（反倾销与反补贴、立案与终裁）各保留为一个节点，因此会形成跨天的进展链。
3. **同日同名互证**：不同发布方在同一主题、同一公布日发布的同名高辨识度报道，**且互证只能来自原文链接**。

聚合链接（Google News 等）不参与互证。实测约 115 组「跨源同日同名」实质是一篇通稿被辛克莱等集团旗下数十家地方台网站转载，若把聚合链接算作独立来源，会凭空造出几十家「独立报道」。泛标题、无发布日期的同名、标题近似和传递关系一律不合并；阶段只在标题明确写出时标注。`/api/events` 与 `/api/events?id=…` 为只读接口，未知编号返回 404，索引未建立时返回空列表而非错误。

当前真实数据下（12,632 条，64 个信源）可成组 21 个事件：18 个来自美国国际贸易管理局公告的案卷进展链（其中 12 个跨天），3 个为中新网与经济观察网同日原文互证。带案号的标题仍为 0，因此「事件」入口尚未上线；接入带案号的官方源后重新运行 `reindex-events` 即可看到更多。

## 更新已部署的实例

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

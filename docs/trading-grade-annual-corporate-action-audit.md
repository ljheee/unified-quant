# 2022–2023 年度公司行为回溯诊断

> 2026-11-28 当前年度 v5 面板与逐事件税输入基于已提交 HEAD `225eaae9484a0621b2a124a850e84dc3f27c942e` 的工作树；A/H 实施提示公告排除及九键发行人补查基于 HEAD `82cbdb1933c66a7f5fce941a91cfd7a046445cec`，v8 北交所索引重复候选核对基于 HEAD `2c5a79015ce823259a3b2d1b3b575f0d027c8721`，早期贝特瑞发行人原件及送红股税额算术核对基于 HEAD `1ec27153ad4e9eb9d86b6c2ce5a794fbaa4a8d38` 的工作树；此前精确查询及北交所代码对照基于 HEAD `ea1ba542d9e6133511516e61d3fc5bb2977d3a15`，面值初查基于 HEAD `b38870717debf4d10b96d036a2d72b49aa26eba7`，配股核验基于 HEAD `b5c6b0311f20935ecd84ca2efb75116d602a780f`，纯送转核验基于 HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f` 的未提交工作树与本机 gitignored 源快照。本文是回溯数据核验，不是历史时点合格证明、完整事件面板或独立质量决定。

## 批量实施公告发现诊断

在已提交 HEAD `d3f348c81cb927770d3d738bdbc7e21d64fc6e1a` 基础上的工作树，以 `dividend-tax-input-audit-v4-20261126.json`（SHA-256 `4365d35e4436852b84bd9199b9722135bf30d17bb766331cf206dfd33977fd98`）为固定来源，对 2023 年 6 月除权的 1,672 个证券/除权日键按源端实施公告日查询巨潮公告。28 个不同公告日的 209 页原始响应已完整分页并缓存；三组检索词与精确证券代码、公告日及实施标题匹配后，1,493 键有单一 PDF 候选，1 键有多个候选，178 键没有精确候选。后者含 144 个北交所代码，其余沪深代码多为 B 股或需独立查找的披露，不可解释为“无公司行为”。候选报告在本机 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-2023-06-v4.json`，SHA-256 `621d27f8dedb557203bd721ce0ec1b8fd30c0dd1bcc5d35227a94d373f4b3bd9`；查询原始字节、参数与响应摘要均在该报告中逐页绑定。

`scripts/capture_issuer_dividend_notices.py` 对单一候选按调用限额分批下载披露主机 PDF，逐份验证 PDF 头、文件大小并记录 SHA-256；既有缓存只读复检，多候选和无候选保持待审。下载报告及 PDF 均在 gitignored 的本机数据根，不随代码提交。候选索引和文件字节只建立回溯来源线索；公告中的境内个人应税现金、送红股面值、持有人资格、历史公告时刻和全窗口事件完整性仍须逐键审阅，不能用检索命中或下载数代替批准。

6 月的 1,493 份首版单一候选 PDF 已全部取得并按报告逐份读回摘要，且 `pdfinfo` 对全部 1,493 份均可解析；首版另 179 键（1 个多候选和 178 个未匹配）保持待审。完整下载报告 `data/trading-grade-history/reports/issuer-notice-capture-20261126/capture-2023-06-complete.json` 的 SHA-256 为 `7bdaafb998b30ae9b995f24683522dc36dfe0a2326eda882e044b2f939248e3b`，报告内每份 PDF 的长度和摘要均与本机缓存复核一致。

同一固定来源审计随后扩至 2022-12-22～2023-12-29 整个除权窗口的 4,034 键、222 个实施公告日：915 页查询响应均按报告读回摘要。首版标题规则只接受少数常见措辞，误漏“权益分配”“现金红利”“股息分派”等标题；该历史报告 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v1.json`（SHA-256 `abb35119ef06285527a26a759bcd18b654adb5bd6599c1c6984e340b2d81bf24`）保留原状，不再作为当前未匹配计数依据。用完全相同的 915 页缓存重新匹配后，年度 v2 报告 **3,552 键单一候选、4 键多候选、478 键未精确匹配**；未匹配中 403 键为北交所代码、45 键为 B 股、30 键为沪深非 B 代码，多候选中 3 键为沪深非 B 代码、1 键为 B 股。这个“非 B”分类只是代码前缀筛选，尚未核准历史 A 股上市资格。v2 路径为 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v2.json`，SHA-256 `e006b40d5b95ba2728ea51e1a176727c8c1ad733d8f532a8d5dfdb6027b46f79`。6 月子集同样由 1,493 个单一候选修正为 **1,499** 个，v5 报告 SHA-256 `f5c4db1e6cc2d04c749ed9afb78f56f28e733ada25a913ca2ace51c2b3c55b15`；原先 1,493 份已下载文件仍逐份有效，新识别的 6 份随年度批次继续下载。北交所缺口需使用当时证券代码及交易所披露主机另查，沪深非 B 代码的未匹配及多候选须逐键复核；这些数字只是发现结果，不是年度公司行为覆盖批准。

进一步从已接入的 Tushare 2K `bse_mapping` 获取 **248** 行新旧代码对照，隔离原始行报告 `data/trading-grade-history/reports/bse-code-mapping-source-20261126.json` 的 SHA-256 为 `4dbe1f2595955f6a56960d8d452d5f1ec4ae5a96a0c512fca9d4eb66ed9a40bf`。该接口[官方文档](https://tushare.pro/document/2?doc_id=375)标明 2,000 积分可查询，北交所也提供[官方对照表](https://www.bse.cn/service/code_mapping.html)；此轮尚未对官方表全部 248 行做独立字节比对，后续交叉核查见下文。按实施公告日早于 2025-05-06 的限制，将 `920` 统一代码映射到当年的旧代码后，同一批 915 页又补出 188 个北交所键：182 个单一候选、6 个多候选；该轮年度发现为 **3,734 单一、10 多候选、290 未匹配**。别名报告 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v4-bse-alias.json` 的 SHA-256 为 `4426632aea4659b15cb0ab8424e51356734e3a764512599fc23b266551ffe132`，逐键绑定原证券代码、同除权日旧代码来源 ID 和双方实施公告日期。188 个统一代码键全部与旧代码来源同除权日成对出现；有些公告日期还不同，因此**不能把新旧代码两条记录当作两次分派**。该匹配仍只是候选发现，未消除剩余 215 个北交所未匹配键，也未完成历史别名、经济权益和应税金额裁决。

进一步逐对比对这 188 个新旧代码来源的现金、股票比例和登记日，**185 对已列数值相同、3 对仅现金字段一侧为 `null` 而另一侧为 `0`、0 对有其他值冲突**；188 对的实施公告日期全部不相同。三对空/零差异是 `920270.XBSE` 2023-09-18、`920575.XBSE` 2023-05-26、`920663.XBSE` 2023-10-16，不能在未读发行人原件前把空值自动改零。215 个北交所未匹配来源键中，188 个恰为这些已找到旧代码公告的成对旧代码键，另 27 个没有该成对匹配；“27”仍只是源键数量，不是独立经济事件数。逐对报告 `data/trading-grade-history/reports/bse-alias-dividend-pair-audit-20261126.json` 的 SHA-256 为 `42b68b147343e9c906a97ac1eafe5d339272be2ceb388344609b42594f93af0a`，绑定来源审计、映射和别名发现三份输入摘要，每对保留双方 ID、日期、数值和候选公告 ID，固定 `economic_approval=false`。

2026-11-27 将缓存的[北交所官方新旧代码表](https://www.bse.cn/service/code_mapping.html)原始 HTML（SHA-256 `46bd31a6ffff462678e9d36569b4ea038c32b72ea6eb7ef6a876f68d4ff37e04`）与上述 Tushare 映射逐行比对：**248 行旧代码、新代码和上市日期全部一致**；5 行证券简称不同，单列记录而不作为代码冲突。原 HTML 的 URL 和摘要也与既有别名来源报告的绑定一致。27 个未成对北交所源键中，**15 键的官方上市日期晚于该次除权日**，另 **12 键不在这份官方对照表**，没有同日或更早上市而仍未匹配的官方映射键。后 12 键的表中缺席不能证明从未上市，须另查生命周期与当期市场资格；前 15 键亦未自动从原始来源审计删除。逐键隔离报告 `data/trading-grade-history/reports/bse-code-mapping-official-crosscheck-20261127.json` 的 SHA-256 为 `12bba1468186b9fe5fb789beb87089380c63fb41959077afd4c1008486c64900`，绑定官方 HTML、原来源报告、Tushare 映射、公告发现和成对来源报告的各自摘要。上述交叉核查不批准经济事件或历史供应商版本。

年度别名报告的 **3,734 个单一候选 PDF** 已全部下载并逐份回读长度与 SHA-256，无字节差异；本机 `pdfinfo` 对全部文件均可解析。完整捕获报告 `data/trading-grade-history/reports/issuer-notice-capture-20261126/capture-annual-v4-complete.json` 的 SHA-256 为 `1b91adade2ae85431d5798dae588d0a27f6eef624159751796a140e6c60877e9`。10 个多候选和 290 个无精确候选保留原状态，不能把 3,734 次下载当作 3,734 个获批准的经济事件。

2026-11-27 发现 `600998.XSHG` 2023-10-12 的源端实施记录是每股资本公积金转增 **0.4 股**，实施公告已在相同 915 页索引缓存中，标题为“2023年半年度资本公积金转增股本实施公告”，旧标题规则未纳入。宽泛的“资本公积金转增股本”规则还会把 `600117.XSHG` 的特殊重整转增公告列为普通候选，因此当前规则只增加有年度/半年度/季度方案期次的转增标题，并保留重整排除。重新匹配后**仅 `600998` 一键改变**，该轮年度结果为 **3,735 单一候选、10 多候选、289 未匹配**；915 页原始响应绑定与上一报告完全相同。该轮发现报告 `issuer-notice-discovery-annual-v6-capitalisation-scoped.json` SHA-256 为 `0d6d07a91589997aafc259ac03eed36ff3068396923ba4601d109ea29d747d1e`。新增发行人 [PDF](https://static.cninfo.com.cn/finalpage/2023-09-27/1217958939.PDF) 载明每股转增 0.4 股、登记股东获配及该转增不涉及扣税；PDF SHA-256 `2e1715bdbf8ac53027e990a8ad783e4475b467eb0f3bfdb2188298bb54a597da`。复用旧缓存并补入此份后，**3,735 份单一候选 PDF** 全部被捕获工具读回摘要；该轮捕获报告 `capture-annual-v6-complete.json` SHA-256 为 `2689940081c391f263d0f040f85f7994ff679eef4e49ee354d9d3b022f4b7114`，新增 PDF 已通过 `pdfinfo`。这是候选补查与原文线索，尚非逐事件经济批准。

随后对 `302132.XSHE` 2023-06-06 未匹配键核对既有深交所发行人代码变更原件：该证券 2023 年实际代码是 `300114`，**2025-02-17** 才启用 `302132`。此前的发行人代码血缘报告 `history-listing-code-lineage-300114-20261121.json` SHA-256 为 `e43f3fac067b343175813e9467b31a842a31c211be3a50c36abf115811c6640a`，逐份绑定上市和改代码公告。用该报告及原 PDF 字节作为可选别名输入后，同一 915 页缓存只新增 `302132` 这一单一候选；该轮年度为 **3,736 单一、10 多候选、288 未匹配**。发现报告 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v7-listing-lineage.json` SHA-256 为 `0d9a3286e3b624fdba2831bd431225b32ed370bf355f50418f0b5c5d93db5b69`；其逐键绑定旧新来源 ID、实施公告日和原始证券代码。捕获报告 `data/trading-grade-history/reports/issuer-notice-capture-20261126/capture-annual-v7-complete.json` SHA-256 为 `d8368ce5855b069c74ed9e56d04feceaaa4bd8d78d341e27af099316c5275ff2`，**3,736 个单一来源键均有 PDF 文件**；旧新代码文件字节摘要同为 `3277c8e67a89fca59984673bcfe722ecc5c3d62667e8dc9a9171764daf1efa55`，对应同一份实施公告。两条来源所列现金、送转比例及登记日相同，实施公告日也相同；逐对报告 `data/trading-grade-history/reports/listing-code-alias-dividend-pair-audit-20261127.json` SHA-256 为 `31ea2e6cfc02737e82c9b875f83c519719fb7b082dd398daec2748c10e6611a6`。**两个来源键不能记成两笔现金权益**。该轮 288 个未匹配键中有北交所 215、B 股 45、沪深非 B 代码 28；后者含前述 21 个重整候选，余 7 键按下表另查。候选、字节和已列金额一致不等于税务评审、历史版本或唯一经济事件批准。

对余下 7 个沪深 A 股键取得披露主机原件或指定报纸刊载的发行人文本。补查工具 `scripts/audit_issuer_dividend_gap_supplement.py` 将来源审计、原索引报告、逐键来源 ID、原件字节摘要、税前金额及登记/除权日期文本锚逐项对照；七键均匹配。原 CNINFO 索引结果仍为 `no_exact_candidate`：部分网页索引标题省略“实施”二字，另有带“实施”的公告也未被当前查询返回，不能把索引无命中理解为无分红。隔离输入 `data/trading-grade-history/reports/issuer-notice-gap-supplement-20261127/supplement-input-v1.json` SHA-256 为 `16898f4b5a8cd010a5df4e96b0714463af0e2fc924dbe46537957b23d5d25f5f`；诊断报告 `supplement-report-v1.json` SHA-256 为 `d0b39659141d12c97006e1472d24cb540da2a282c42cd16a17a4370a0926d272`。原件缓存在同一 gitignored 目录的 `pdfs/`，逐份摘要和来源 ID 在报告中；未改写 v7 索引发现或既有捕获报告。

再核对 `000810.XSHE` 2023-05-18 的两个候选：[实施公告](https://static.cninfo.com.cn/finalpage/2023-05-11/1216792424.PDF)与另一份“实施 2022 年度权益分派导致要约收购价格调整”的提示公告。后者只谈要约收购价格，不是第二份权益实施公告；标题匹配规则已排除该类关联公告，回归测试先在旧规则下复现误报。同一 915 页原始查询缓存重新匹配后，仅此键从多候选转成单一候选，该轮报告 v8 为 **3,737 单一、9 多候选、288 未匹配**；发现报告 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v8-offer-price-excluded.json` SHA-256 `1183f980ac49d506d1cf5cb7a0d2c26e9173bc95b9d80401dca3d1d30e789aee`。捕获报告 `data/trading-grade-history/reports/issuer-notice-capture-20261126/capture-annual-v8-complete.json` SHA-256 `9b5aafee50a6de93dbab5d577cab98dee1e4b9670d3bea22631e668a2bc88f58`，**3,737 个单一来源键均已读回 PDF 摘要**。北交所配对 v3、官方映射交叉 v3、深市旧新代码配对 v2 的 SHA-256 依次为 `f13dac59b96ab9361f47f1a81a929f69d957549b298624e718f824dc11b1c938`、`11d142e0114b186a0cd6ac0124df9c74d61b1cc409cd30e53a5808ff33265e13`、`bdc8b4fa2ec70c118f4e9d6b6a9cec13bb4f285280a46ed4298fa1f08560c3f5`；前两份仍为 188 对来源、248 行官方代码/上市日期一致，后一份仍为 1 对深市旧新来源同公告。七键补查重新绑定 v8 发现报告后输出 `supplement-report-v3-v8-bound.json`，SHA-256 `178bf267d4dfe544d6a573b1e3806e80fcde1595534757478827e441e03b56fb`，原七份 PDF 和金额/日期文本结论未变。所有 v7 及更早报告保留为历史快照；本轮只收窄误报候选，不批准经济事件或历史时点。

随后对 `601186.XSHG` 2023-08-02 与 `601390.XSHG` 2023-07-28 复核，发现 v8 把两份 A/H 股“利润分配实施的提示性公告”误当成完整 A 股实施公告：提示文只列两地时间安排并明确完整 A 股公告另行发布，且没有每股现金金额。标题规则现排除此类“提示性公告”，同一 915 页缓存只把这两键从单一候选改为未精确匹配；v9 年度为 **3,735 单一、9 多候选、290 未匹配**，报告 `data/trading-grade-history/reports/issuer-notice-discovery-20261126/issuer-notice-discovery-annual-v9-implementation-notice-excluded.json` SHA-256 `36f4b631b2dfb207eff86b168ba2aa5dad563c20356aa7e045a879ed686968c7`，捕获报告 `capture-annual-v9-final-complete.json` SHA-256 `41d99bef99ced1a576960d89cf7ff2b54fd687606fa930e30891f19ede84f3c9` 读回 **3,735 份 PDF**。

两键的正式原件分别为 [中国证券报 2023-07-25 版面 PDF](https://epaper.cs.com.cn/zgzqb/images/2023-07/25/B012/zqB01225.pdf)（该版包含[中国铁建实施公告文本](https://epaper.cs.com.cn/zgzqb/html/2023-07/25/nw.D110000zgzqb_20230725_2-B012.htm)）和[中国中铁发行人官网实施公告 PDF](https://www.crecg.com/web/articleFileDir/2023-07/21/dc60b7adec9d491880f0650aacdf2fe9.pdf)。前者载明 A 股每股含税现金 **0.28 元**、登记日 **2023-08-01**、除权日 **2023-08-02**，境内个人暂不扣税、卖出时按持有期差别化计税；后者载明每股含税现金 **0.20 元**、登记日 **2023-07-27**、除权日 **2023-07-28**，同样给出境内个人差别化税率。两份 PDF SHA-256 分别为 `ade7236bb799e456e70bcc01e25c824a92c6892cc5c47fec88049290a7a2f6a9`、`60b41d6cb503e6d50aed4786765c9e02a4ee34498ac9e0b3648a252d9273a37d`。九键补查输入 `supplement-input-v2.json` SHA-256 `24a2c1aae74975f083a5018e42e04ca4946f8da4731bcbbb475fe985d49e8295`；绑定 v9 的报告 `supplement-report-v4-v9-bound.json` SHA-256 `2b3e207d12af6d4f91b7d9822f0262a2f0deba995fe81938f7feb0408eb39923` 对九个来源 ID、PDF 字节及金额/日期锚全部匹配。索引状态仍为 `no_exact_candidate`，本次仍不批准逐事件税务事件、历史 09:00 可得性或整窗完整覆盖。

其余沪深普通 A 股多候选中，`002866.XSHE` 2023-05-16 与 `688516.XSHG` 2023-07-04 均是实施公告加同日更正，须成对读。前者[原公告](https://static.cninfo.com.cn/finalpage/2023-05-09/1216766005.PDF)写每 10 股含税现金 0.40 元，却把登记/除权日误写为 2022 年；[补充更正](https://static.cninfo.com.cn/finalpage/2023-05-09/1216768308.PDF)改为 **2023-05-15 / 2023-05-16** 并声明其他内容不变，来源每股含税 0.04 元与原公告一致。后者[原公告](https://static.cninfo.com.cn/finalpage/2023-06-28/1217145867.PDF)写参与分配股东每股含税现金 **1.5963 元**；[更正](https://static.cninfo.com.cn/finalpage/2023-06-28/1217147578.PDF)只修正按总股本折算的虚拟除权参考现金为 **1.5885 元**，声明其他内容不变，不能把 1.5885 元用作持有人现金权益。只读工具 `scripts/audit_issuer_notice_corrections.py` 对两键的来源 ID、原/更正候选 ID、PDF 字节、税前金额及更正文本锚逐项核对；隔离输入 `data/trading-grade-history/reports/issuer-notice-multiple-audit-20261127/correction-input-v1.json` SHA-256 `fdb0fa5a54a78ef1f2049abf8e0edb7054b1f8cbda70a4e31dc89eea63d5fecb`，报告 `correction-report-v1.json` SHA-256 `8f53f93beb926f08b9b81b7be5215d50993dd1a44ac7b85c5593e0d81bb54f98`。两键仍保持索引 `multiple_candidates` 状态，报告不批准真实税务事件、完整年度覆盖或历史 09:00 可得性。

北交所新旧代码别名匹配产生的其余 6 个多候选键又显示另一种情况：每键两个索引 ID 指向**字节完全相同**的实施公告 PDF，文件首页都写当年旧证券代码。`920395`、`920471`、`920533`、`920651`、`920663`、`920779` 六键分别匹配旧代码 `836395`、`832471`、`833533`、`832651`、`837663`、`830779`；6 对共 12 份 [巨潮披露 PDF](https://static.cninfo.com.cn/finalpage/2023-08-31/1217737731.PDF) 由原索引 URL 下载并各自复核摘要。只读工具 `scripts/audit_issuer_notice_duplicate_candidates.py` 绑定来源记录、两个公告 ID/URL、旧代码文本与相同文件字节，隔离输入 `data/trading-grade-history/reports/issuer-notice-multiple-audit-20261127/bse-duplicate-input-v1.json` SHA-256 `97a32a5dae4bef0afd648de0183421f899c8aa1986982990d7293a30f05a1f08`，诊断报告 `bse-duplicate-report-v1.json` SHA-256 `4c1c3796e049ddd9061f0c2922dc67fa765bb2820e2349e14b10759869dd8258`。这只解决同键索引候选重复，原发现报告仍为 9 个多候选；旧新代码成对来源的 3 组 `null`/`0` 差异、历史市场资格及境内个人应税口径仍须分别裁决，不能凭 PDF 字节相同重复或合并现金权益。

| 来源键 / 除权日 | 原件 | 税前现金 / 股 | PDF SHA-256 |
| --- | --- | ---: | --- |
| `000419.XSHE` / 2023-08-04 | [深交所 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-07-28/d126dd8b-40d0-4029-b21c-c777442478bb.PDF) | 0.15 元 | `b11a2d308e6bed93278d605b45cb7471c382b6924c799a3dc3d8eb454ef87e73` |
| `000600.XSHE` / 2023-06-29 | [深交所 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-06-20/09ea661c-0265-41d4-85aa-f9d418bcd21a.PDF) | 0.03 元 | `a35c8a081bf18000beb40d0ec564bf120a2d96f8450687eefc9d23c72c5debbc` |
| `000726.XSHE` / 2023-06-16 | [深交所 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-06-09/a24737c8-6a7f-4955-a382-a567b9abee82.PDF) | 0.10 元 | `5d27bb927357291a185869b363bfd04ca786c055e5a522a0aa09e6358bb69c8e` |
| `002048.XSHE` / 2023-06-14 | [深交所 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-06-07/20e9c556-1f39-4681-9ff6-980c7befe592.PDF) | 0.25 元 | `89d7a43e87030b7935f8fc4b9c1dcdd1ef665cd9f32b9125ccf56b95b201eed4` |
| `002579.XSHE` / 2023-06-20 | [深交所 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-06-14/44a5ad5e-8f76-4f5d-b333-809d049c8a8b.PDF) | 0.08 元 | `fd688a25d1c04c6d375083eb63bd5c1a0fdae2d317f3380f65438d4d30cb597e` |
| `300127.XSHE` / 2023-06-15 | [巨潮 PDF](https://static.cninfo.com.cn/finalpage/2023-06-07/1217012455.PDF) | 0.40 元 | `73996bbda973203968c4a918e41e5c6e9835f923c7ac7e6f38530fc8f2cd485f` |
| `688195.XSHG` / 2023-04-26 | [中国证券报发行人公告版面 PDF](https://epaper.cs.com.cn/zgzqb/images/2023-04/19/B012/zqB01219.pdf) 与[单篇网页](https://epaper.cs.com.cn/zgzqb/html/2023-04/19/nw.D110000zgzqb_20230419_3-B012.htm) | 0.14 元 | `a4daf0213209e851d7bf68ff351b1d59ba33ec52c304c4e620e956328e456e3d` |

境内个人普通 A 股账户按公告的**含税金额**核对这些来源键，不能把 QFII、首发前限售股或 B 股的扣税后列当作该账户入账额。`000726` 同一公告还列 B 股，诊断只核对其 A 股登记与除权安排。`688195` 的报纸 PDF 同版有多家公告，文本提取交错；单篇网页可核税前金额和境内自然人持股期补税条款，日期表在版面 PDF。补查只是来源定位与数值文本核对，**没有**逐事件税务批准、全窗口完整性、历史供应商版本或 09:00 可见性证明；这些键仍不得直接进入真实 v7 事件面板。

2026-11-27 逐页回读并复核上述 **915 页**缓存的响应摘要，核查 **3,754 个候选公告引用**的原始 `announcementTime`、代码和 PDF 路径：全部候选公告日早于各自除权日；其中 **3,355** 个时间值恰为北京时间 `00:00:00`，应视为时间精度未定的午夜值，不能解释成真实发布时刻；其余 **399** 个有日内时分秒。隔离报告 `data/trading-grade-history/reports/issuer-notice-timestamp-audit-20261127.json` 的 SHA-256 为 `bf59a5bd47aa76d21e1a0e059cd693b1f915c06c80cd59ad1705e0728ed7c352`，绑定别名发现报告 SHA-256、每页响应字节及逐候选时间分类。日期早于除权日只是一条回溯公告索引线索，不能证明历史供应商版本、历史 09:00 可得性或事件经济口径。

对新增的 `600998` 候选按相同方法增量重算，该轮 **3,755 个候选引用**中 **3,356** 个午夜时间精度未定、**399** 个有日内时分秒，全部公告日期仍早于除权日。该轮时间报告 `data/trading-grade-history/reports/issuer-notice-timestamp-audit-v2-20261127.json` SHA-256 为 `3e393e363e1a68aacc4147d422bda4285078ccc018fc87aa320a180620d74ce6`；旧报告保持历史快照。

代码别名补查后，该轮 **3,756 个候选引用**中 **3,357** 个午夜时间精度未定、**399** 个有日内时分秒，仍为同一批 915 页原始响应。该轮时间报告 `data/trading-grade-history/reports/issuer-notice-timestamp-audit-v3-20261127.json` SHA-256 为 `00c0ea2bc10c9e50301e4f38b886a1dd1d74343f2ec84f7d0457a58325b70dc5`；候选引用多于唯一 PDF，因为 `300114/302132` 绑定同一公告。

要约收购价格调整提示公告剔除后，v8 的 915 页缓存对应 **3,755 个候选引用**，其中 **3,356** 个午夜时间精度未定、**399** 个有日内时分秒，日期仍均早于除权日。时间报告 `data/trading-grade-history/reports/issuer-notice-timestamp-audit-v4-20261127.json` SHA-256 `98b8e680fa09616c608b048cc9f90afd60a71bc11aa4fe07406bc6e1be9b0f09`，绑定 v8 发现报告与原始响应字节；午夜值仍不能证明实际发布时间或历史 09:00 可得性。

A/H 提示公告剔除后，当前 v9 的 915 页缓存对应 **3,753 个候选引用**，均早于除权日；其中 **3,354** 个为精度未定的午夜值，**399** 个有日内时分秒。时间报告 `data/trading-grade-history/reports/issuer-notice-timestamp-audit-v5-20261128.json` SHA-256 `4cfe89117f19e74b9d4bfc7efe9ef5fb466a9441528325384de42f353ee710ea` 绑定 v9 发现报告与原始响应字节；该报告仍不证明实际发布时间或历史 09:00 可得性。

## 核验范围与结果

对 2022-12-22 至 2023-12-29 的 249 个交易日，已按 owning reader 读回两年 canonical 与 460 个分红公告日分区。[交易级训练进度](trading-grade-progress.md)记录了 4,490 次可观测复权因子变化、3,734 次本地实施分红匹配、756 次未匹配的进一步分类。这里单独核验实施记录中现金字段双空的 **80 个证券/除权日键**：Tushare 原始记录保持不变，不把空现金自动改成零。

2026-11-22 的 TDX XDXR 回溯响应覆盖这 80 只证券，原始响应按证券保存。其中 **60 键**有同日类别 1 事件，TDX 股票比例与 Tushare `stk_div` 在 `1e-5` 股/股内相同且 TDX 现金为零；这只说明数值一致，不能据此认定经济性质、现金和合资格持有人。对其中 `002021.XSHE` 的进一步核验已经发现持有人资格有差异的重整转增，见下文。另 **20 键**没有同日类别 1 事件，只有类别 9/15 或 15；事件类别本身不能证明股东权益。逐项发行人披露文本均记载这些重整转增股份不向原股东或原出资人分配，且所述方案每 10 股转增比例与 Tushare 原始记录在 `1e-6` 股/10 股内一致。它们是**特殊重整整窗口排除候选**，不能作为普通持仓股票应收入账。

TDX 回溯报告为本机 `data/trading-grade-history/reports/history-annual-pure-share-tdx-20261122.json`，SHA-256 `431240e0e0d305e3a0073b754ceefc1d525734b5447e2b3c979ed138a9d32d2d`。发行人交叉报告 v2 为 `data/trading-grade-history/reports/history-annual-pure-share-issuer-v2-20261122.json`，SHA-256 `8763831b3b4fc27d47173cfa31c5d255003be0ad7ba6df71339cb4d2e4e0a64d`。后者绑定前者字节摘要、20 条原始分红记录 ID、每份披露文件的 URL 和本地字节 SHA-256，并对证券代码、非原持有人分配条款和方案比例作机械核对。两个报告、原始 TDX 响应及公告字节均位于 gitignored 的 `data/`，不随仓库提交。

## 20 个特殊重整候选的披露来源

表中比例是**方案转增比例**，不是持仓应收比例；链接指向发行人披露 PDF 或指定信息披露报纸刊载的发行人公告。机械核验使用的 20 份主来源，其 URL 路径日期均早于所列除权日；`600654.XSHG` 的补充执行完毕公告则晚于除权日。路径日期和今天下载的文件不能证明当年的具体发布时间、供应商版本或开盘前可得性。

| 标的 / 除权日 | Tushare 每 10 股方案比例 | 发行人披露来源 |
| --- | ---: | --- |
| `002122.XSHE` / 2022-12-22 | 6.28 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2022-12-16/1215367221.PDF) |
| `002366.XSHE` / 2022-12-22 | 14 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2022-12-16/1215368236.PDF) |
| `600601.XSHG` / 2022-12-23 | 9 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2022-12-22/1215418469.PDF) |
| `600654.XSHG` / 2022-12-23 | 11.9014343 | [重整计划](https://static.cninfo.com.cn/finalpage/2022-12-08/1215302025.pdf)；[执行完毕公告](https://static.cninfo.com.cn/finalpage/2022-12-24/1215440683.PDF)在除权日后 |
| `603603.XSHG` / 2022-12-23 | 13.26764 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2022-12-22/1215417229.PDF) |
| `600666.XSHG` / 2023-02-20 | 15 | [重整转增实施公告](https://paper.cnstock.com/html/2023-02/14/content_1725187.htm) |
| `002721.XSHE` / 2023-11-17 | 18 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-11-16/1218352058.PDF) |
| `600117.XSHG` / 2023-12-01 | 21.1459 | [重整转增公告](https://paper.cnstock.com/html/2023-11/30/content_1848282.htm) |
| `002157.XSHE` / 2023-12-08 | 16.23 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-02/1218498400.PDF) |
| `000711.XSHE` / 2023-12-18 | 17.90921 | [重整计划](https://static.cninfo.com.cn/finalpage/2023-11-11/1218307960.PDF)；[实施进展](https://static.cninfo.com.cn/finalpage/2023-12-16/1218633765.PDF)记载转增股登记至管理人账户 |
| `000796.XSHE` / 2023-12-20 | 10 | [重整转增公告](https://disc.static.szse.cn/download/disc/disk03/finalpage/2023-12-13/5128c1c1-afef-4ee5-8d15-97350255f66e.PDF) |
| `002482.XSHE` / 2023-12-20 | 14.4 | [重整转增公告](https://paper.cnstock.com/html/2023-12/14/content_1854149.htm)；[复牌公告](https://disc.static.szse.cn/disc/disk03/finalpage/2023-12-20/2902b8ef-da3f-4e96-88c1-4dbb8e80c7ff.PDF)记载全部转增股登记至管理人账户 |
| `600136.XSHG` / 2023-12-21 | 25 | [重整转增公告](https://paper.cnstock.com/html/2023-12/20/content_1856285.htm) |
| `600759.XSHG` / 2023-12-25 | 8.33 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-22/1218685288.PDF) |
| `000620.XSHE` / 2023-12-26 | 20.9582 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-20/1218666665.PDF) |
| `600306.XSHG` / 2023-12-26 | 8.5 | [重整转增公告](https://epaper.cs.com.cn/zgzqb/html/2023-12/20/nw.D110000zgzqb_20231220_7-B009.htm) |
| `603030.XSHG` / 2023-12-26 | 9.71919 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-23/1218705503.PDF) |
| `300010.XSHE` / 2023-12-27 | 13.8 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-20/1218675470.PDF) |
| `002086.XSHE` / 2023-12-29 | 15.9 | [重整转增公告](https://static.cninfo.com.cn/finalpage/2023-12-23/1218707071.PDF) |
| `600589.XSHG` / 2023-12-29 | 11 | [重整转增公告](https://paper.cnstock.com/html/2023-12/27/content_1859015.htm) |

`600666.XSHG` 的[实施公告](https://paper.cnstock.com/html/2023-02/14/content_1725187.htm)同时说明方案按每 10 股转增 15 股，计划新增 1,840,989,360 股；其中 304,802,757 股未登记并注销，实际登记转增 1,536,186,603 股。Tushare 的 `stk_div=1.5` 与**方案**相符，却不能表示原股东获配或实际登记比例。这是不能把源端“分红/转增”字段直接当持仓权益的具体反例。

## 60 个 TDX 数值一致键的后续核验

`002021.XSHE` / 2023-12-29 虽有 TDX 类别 1、每 10 股约转增 7.525232 股、现金零，发行人[12 月 25 日实施公告](https://static.cninfo.com.cn/finalpage/2023-12-25/1218709560.PDF)却说明这是重整：拟转增 517,596,819 股，原应向控股股东和首任实际控制人分配的 105,688,798 股全部无偿让渡，剩余 411,908,021 股拟分给其他登记股东；[12 月 29 日进展公告](https://static.cninfo.com.cn/finalpage/2023-12-29/1218750668.PDF)记载实际登记转增 517,596,783 股，其中 411,907,985 股登记至其他股东账户。故源端总转增比例不能描述**所有持有人**的统一应收；此键暂列持有人资格有差异的特殊重整整窗口排除候选，而非普通纯送转。两份公告与源记录的字节绑定见本机 `data/trading-grade-history/reports/history-annual-mixed-restructuring-002021-20261123.json`，SHA-256 `a3d55aaa6e4cb47cf5eec0f70c95109554c9e948d9f3ed6f55213b37f21d59f4`。除权日公告不能证明开盘前可见；12 月 25 日公告的路径日期也不是独立时戳证明。

对其余键的公告发现阶段，先从当前 CNINFO 查询结果中取得 **47 份除权日前的候选实施公告 PDF**，逐份保存原始字节和 SHA-256。机械核对可在全部 47 份文本中找到证券代码、除权日期及与源端比例相同的每股或每 10 股转增数字；24 份命中明确零现金表述的文本规则。数字、关键词或“未命中”均不构成经济分类或零现金的独立裁决。缓存查询原有 12 键未取得公告，随后全部补到发行人/交易所披露主机或指定披露报纸的实施文本：6 份披露主机 PDF、6 份指定报纸页面。先前取得的 3 份 PDF 镜像与披露主机 PDF 逐字节相同；3 份转载保留为发现线索，不充当原始披露证据。北交所三个官方 PDF 首次响应返回原址 302 并设置短期 cookie；同一会话携带该 cookie 重试，已取得并读回原文字节。CNINFO 查询过程遇到 403，未把检索无命中视为公告不存在。47 份的本机候选审计为 `data/trading-grade-history/reports/history-annual-pure-share-agreed-cached-audit-v3-20261123.json`，SHA-256 `242da42a50e3819d73a8d13fc0d3a8945ecce36afc223596d2b3a17cd3e8591b`；补充 12 份的字节审计为 `data/trading-grade-history/reports/history-annual-pure-share-issuer-supplement-20261123.json`，SHA-256 `45c42318b46c4e08b44d04e11ff1b4c0216d62f13a448067d42c6e52b3962a45`。两份均标记 `retrospective_diagnostic_only`。下面的链接供逐项复查，表内不标注“普通股东权益已获通过”。

| 标的 / 除权日 | 已取得的候选实施公告 |
| --- | --- |
| `300700.XSHE` / 2023-04-04 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-03-29/1216243520.PDF) |
| `300586.XSHE` / 2023-04-26 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-04-19/1216456062.PDF) |
| `002943.XSHE` / 2023-05-04 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-04-25/1216547314.PDF) |
| `000100.XSHE` / 2023-05-08 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-04-26/1216581246.PDF) |
| `603950.XSHG` / 2023-05-10 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-04/1216740642.PDF) |
| `603300.XSHG` / 2023-05-18 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-12/1216798890.PDF) |
| `600353.XSHG` / 2023-05-19 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-15/1216814039.PDF) |
| `600308.XSHG` / 2023-05-29 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-23/1216874042.PDF) |
| `301011.XSHE` / 2023-05-30 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-22/1216862667.PDF) |
| `688238.XSHG` / 2023-05-30 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-24/1216885543.PDF) |
| `002919.XSHE` / 2023-05-31 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-25/1216896529.PDF) |
| `300895.XSHE` / 2023-05-31 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-24/1216897224.PDF) |
| `301321.XSHE` / 2023-05-31 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-25/1216897896.PDF) |
| `688109.XSHG` / 2023-05-31 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-24/1216885881.PDF) |
| `301302.XSHE` / 2023-06-01 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-25/1216898655.PDF) |
| `300795.XSHE` / 2023-06-02 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-26/1216921508.PDF) |
| `688636.XSHG` / 2023-06-02 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-05-27/1216920382.PDF) |
| `300581.XSHE` / 2023-06-09 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-01/1216965562.PDF) |
| `603032.XSHG` / 2023-06-12 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-06/1216993140.PDF) |
| `688081.XSHG` / 2023-06-12 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-06/1216992682.PDF) |
| `300658.XSHE` / 2023-06-13 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-06/1216993716.PDF) |
| `688189.XSHG` / 2023-06-13 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-07/1217000880.PDF) |
| `688766.XSHG` / 2023-06-14 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-08/1217012497.PDF) |
| `688135.XSHG` / 2023-06-15 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-08/1217011824.PDF) |
| `301051.XSHE` / 2023-06-16 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-08/1217021802.PDF) |
| `601020.XSHG` / 2023-06-16 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-09/1217022632.PDF) |
| `688207.XSHG` / 2023-06-16 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-09/1217021906.PDF) |
| `688798.XSHG` / 2023-06-16 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-12/1217034980.PDF) |
| `002153.XSHE` / 2023-06-19 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-12/1217027650.PDF) |
| `603703.XSHG` / 2023-06-19 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-13/1217043085.PDF) |
| `301236.XSHE` / 2023-06-20 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-13/1217045038.PDF) |
| `688776.XSHG` / 2023-06-26 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-16/1217073630.PDF) |
| `688039.XSHG` / 2023-06-28 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-20/1217098675.PDF) |
| `601518.XSHG` / 2023-06-29 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-21/1217106440.PDF) |
| `002936.XSHE` / 2023-07-03 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-06-21/1217106743.PDF) |
| `688793.XSHG` / 2023-07-12 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-06/1217218696.PDF) |
| `000803.XSHE` / 2023-07-13 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-06/1217217565.PDF) |
| `603709.XSHG` / 2023-07-14 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-08/1217236315.PDF) |
| `603033.XSHG` / 2023-07-17 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-11/1217263393.PDF) |
| `688466.XSHG` / 2023-07-17 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-11/1217263906.PDF) |
| `688737.XSHG` / 2023-07-18 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-07-11/1217264590.PDF) |
| `300583.XSHE` / 2023-08-25 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-08-18/1217563705.PDF) |
| `688311.XSHG` / 2023-08-25 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-08-19/1217576321.PDF) |
| `688072.XSHG` / 2023-09-28 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-09-22/1217918141.PDF) |
| `600998.XSHG` / 2023-10-12 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-09-27/1217958939.PDF) |
| `688335.XSHG` / 2023-10-13 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-09-29/1217982135.PDF) |
| `688516.XSHG` / 2023-11-17 | [实施公告](https://static.cninfo.com.cn/finalpage/2023-11-13/1218315213.PDF) |

## 补充实施文本与来源级别

以下 12 份另从公开检索取得，并在本机逐份保存原始字节、URL、SHA-256 与源记录 ID。所列日期是除权日；URL 路径日期早于除权日的键，也只能证明今天取得的文件路径写了该日期，不能证明当年开盘前可见。四份报纸网页把相关日期表格嵌成图片，文本提取未能核对具体除权日；`002795` 的报纸 PDF 是多公告同页，已人工定位发行人公告，机械关键词仍按整页扫描。第三方镜像和转载仅作发现线索。三个北交所证券在 2023 年公告中分别使用旧代码 `833575`、`836270`、`837663`。

| 标的 / 除权日 | 实施文本 | 来源级别及待核点 |
| --- | --- | --- |
| `300442.XSHE` / 2023-05-24 | [深交所发行人 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-05-16/c526167d-cff7-425a-9341-5d09be3e86d7.PDF) | 交易所披露主机；每 10 股转 8、不派现金；本机 SHA-256 `a70ce17aac985d02a09b0663e3cc0ca8ce5522be3e3ed374d63a21cf140ec497`，与[先前镜像](https://pdf.dfcfw.com/pdf/H2_AN202305161586685648_1.pdf)逐字节相同 |
| `920575.XBSE` / 2023-05-26 | [北交所发行人 PDF](https://www.bse.cn/disclosure/2023/2023-05-17/b89ae64699664dc783aa94b6a4ecbb15.pdf) | 交易所披露主机、旧代码 `833575`；每 10 股转 10；本机 PDF SHA-256 `364933762d7c172ceef068f3b8802e44944c1ca9fbd198d1db481242c904c48c`，与[此前镜像](https://pdf.dfcfw.com/pdf/H2_AN202305171586726138_1.pdf)逐字节相同；现金经济口径待裁决 |
| `002795.XSHE` / 2023-06-01 | [证券时报发行人公告](https://epaper.stcn.com/att/202305/25/cf0273d9-724c-4ac6-9715-4ffc8f116a20.pdf) | 指定披露报纸；同页多公告，已定位永和智控 2023-038，载明每 10 股转 4 且不现金分红 |
| `000657.XSHE` / 2023-06-09 | [中国证券报发行人公告](https://epaper.cs.com.cn/zgzqb/html/2023-06/02/nw.D110000zgzqb_20230602_3-B047.htm) | 指定披露报纸；代码、每 10 股转 3、不现金分红、登记日与除权日均在实施正文；本机页面 SHA-256 见补充报告 |
| `688327.XSHG` / 2023-06-13 | [中国证券报发行人公告](https://epaper.cs.com.cn/zgzqb/html/2023-06/07/nw.D110000zgzqb_20230607_5-B020.htm) | 指定披露报纸；代码、每股转 0.4 与登记股东条款可核，日期表为图片，除权日文本核对仍缺 |
| `603737.XSHG` / 2023-06-16 | [中国证券报发行人公告](https://epaper.cs.com.cn/zgzqb/html/2023-06/09/nw.D110000zgzqb_20230609_2-B020.htm) | 指定披露报纸；代码、每股转 0.4、无差异化分派与登记股东条款可核，日期表为图片，除权日文本核对仍缺 |
| `688339.XSHG` / 2023-07-05 | [巨潮发行人 PDF](https://static.cninfo.com.cn/finalpage/2023-06-29/1217155733.PDF) | 发行人披露主机；每股转 0.4，A 股登记股东获配；现金经济口径仍待裁决 |
| `603990.XSHG` / 2023-07-07 | [上海证券报发行人公告](https://paper.cnstock.com/html/2023-06/30/content_1788316.htm) | 指定披露报纸；每股转 0.3，但回购专户不参与，除权参考价按流通股份变动比例约 0.29868 计算；日期表为图片 |
| `600326.XSHG` / 2023-08-08 | [中国证券报发行人公告](https://epaper.cs.com.cn/zgzqb/html/2023-08/01/nw.D110000zgzqb_20230801_2-B024.htm) | 指定披露报纸；每股转 0.3；同页含另份转债调价公告，实施公告正文的日期表为图片，不能把另一公告的现金字段当成本次字段 |
| `920270.XBSE` / 2023-09-18 | [北交所发行人 PDF](https://www.bse.cn/disclosure/2023/2023-09-08/c0b4eb31c0ca40d99593ecb197ac1643.pdf) | 交易所披露主机、旧代码 `836270`；每 10 股转 10、登记股东获配；本机 PDF SHA-256 `63b444598df3dfd3bbfbf8ed7989ed45555261d7292556ae7b09b5863634a45e` |
| `002982.XSHE` / 2023-09-28 | [深交所发行人 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-09-20/91c902f0-0b36-4115-9fe9-e36bbd38ac42.PDF) | 交易所披露主机；每 10 股转 4、不现金分红；实施公告写回购专户不参与但未载实际扣股数；次日公告证实扣除 0 股；本机 SHA-256 `d1d52907263038eddb5df0df6b8f71ca2c7b91dbe325df9514889cf6502848e0`，与[先前镜像](https://pdf.dfcfw.com/pdf/H2_AN202309201599460383_1.pdf)逐字节相同 |
| `920663.XBSE` / 2023-10-16 | [北交所发行人 PDF](https://www.bse.cn/disclosure/2023/2023-09-27/e5219f9f0ff94419b7749c8a144efa86.pdf) | 交易所披露主机、旧代码 `837663`；每 10 股转 10、登记股东获配；本机 PDF SHA-256 `dbd0b197a67a15ba6fbc73ab9bc29b967d6b81eacac9268bfd12de0d7db0b36b` |

三个北交所官方 PDF 均已独立读回，文本中的旧证券代码、除权日、每 10 股转 10 和登记股东条款与回溯记录相符。文中税务段的“派发 0 元”不是单独的现金分红审核结论；完整经济裁决仍须逐项检查整份公告及其他事件。

## 59 键经济核验分流

本机 `data/trading-grade-history/reports/history-annual-pure-share-economic-triage-20261123.json`（SHA-256 `9c9efc6e043f8fe1156ac3bc998290ab0fa092d3c6a59377cb3d9e43240fac76`）逐键读回受治理 Tushare 实施记录、TDX 回溯行和上述 59 份实施文本，绑定原始记录 ID、公告字节摘要及分红 store 代次。`600326.XSHG` 的指定报纸页面把转股价调整与编号 `2023-45` 的分派实施公告排在一起；审计现从后者标题起截取实施正文，并在报告记录定位方式，原页面字节摘要不变。59 键的 `cash_div` 与 `cash_div_tax` 均为空、TDX 同日现金数值均为零且股票比例一致；其中 58 键的源端股票成分为资本公积转增，`688466.XSHG` 的股票成分为送红股。28 份文本命中明确不派现金的机械规则，31 份没有命中；后者仍须检查完整实施方案，前者也不能仅凭关键词签发经济零现金决定。报告按税务、回购专户和现金文本核验需求分流，所有 59 键保持 `deferred`，不是 review v4 的批准清单。

报告现另存 59 键各自实施方案段摘录、37 份公告中的扣税说明摘录，便于逐项阅读；没有扣税段的 22 份不能据此认定税额为零。文本抽取有两处特别处理：[润泽科技 `300442.XSHE` 的 PDF](https://disc.static.szse.cn/disc/disk03/finalpage/2023-05-16/c526167d-cff7-425a-9341-5d09be3e86d7.PDF)跨页处把页码拼进“每 10 股转增 8 股”，报告只摘第一页可辨的方案；[永和智控 `002795.XSHE` 的指定报纸 B1 版](https://epaper.stcn.com/att/202305/25/cf0273d9-724c-4ac6-9715-4ffc8f116a20.pdf)混排基金公告和其他公司表格，报告仅抽取左下角该公司的实施公告。两份公告的原始字节摘要保持不变，页面图像与隔栏抽取文本分别核对其转增比例和不派现金文本；摘录仍不能替代原公告复核。

[TCL 科技 `000100.XSHE` 的实施公告](https://static.cninfo.com.cn/finalpage/2023-04-26/1216581246.PDF)虽写“股本剔除回购股份后”，但其分派基数、转增前总股本及股本变动表总股本均为 `17,071,891,607` 股，没有公告证据表明存在非零回购专户排除；`301321.XSHE` 更明确写“剔除已回购股份 0 股”。`002982.XSHE` 的实施公告虽写回购专户不参与，但[发行人次日刊登的后续公告](https://epaper.stcn.com/att/202309/29/e6f49b6c-6501-418a-8aee-46e54e0d28ed.pdf)明确其 2023-09-27 登记日回购专户为 0 股，参与转增股数 `101,881,826` 股等于总股本；本地原版报纸 PDF SHA-256 为 `ee27cc214317f7ddb1ea615db3dcb29ef34f566ee8329df23be754cba9510b9f`。报告将这三个键标为零差额措辞，不列入下述 12 个实际排除键。次日公告可作回溯事实交叉，不能证明除权前已公开。不能按“回购”关键词自动扩大排除集合。

实施公告中有 **12 键**明确从分派基数排除非零回购专户：`603300.XSHG`、`002919.XSHE`、`688766.XSHG`、`688798.XSHG`、`603703.XSHG`、`688039.XSHG`、`603990.XSHG`、`688793.XSHG`、`688466.XSHG`、`688737.XSHG`、`688311.XSHG`、`688516.XSHG`。报告逐项保存相应公告片段，并用 owning reader 核验除权日前一交易日及除权日的 canonical-v2 因子与代次：12 键的因子比值增量均与源端普通持有人获配比例不同。现另从这 12 份实施公告的实际股数和转增比例独立计算全股本口径的流通股份变动比例，并与因子比值逐项并列。`002982.XSHE` 的实施公告未给出最终回购股数；次日公告确认实际排除 0 股、全股本参考比例为 `0.4`。这 12 键的两种比值也不完全相同：例如 `603300.XSHG` 公告股数算得约 `0.39773382`，canonical 因子比值增量约 `0.39954797`；`002982.XSHE` 的因子增量约 `0.40019763`，甚至高于普通持有人每股获转 `0.4`。因此因子比值不能反推公告的除权参考比例，也不能凭与获配比例的差额证明回购摊薄或给出真实除权参考价；参考价还须独立核对原始前收、现金和价格舍入。报告中的计算是回溯诊断，不是历史时点或价格质量裁决。`002982.XSHE` 的官方 URL 路径写 `2023-09-20`，源端 `imp_ann_date` 与公告落款为 `2023-09-21`；报告分别记录二者，review v4 的 `issuer_notice_date` 应绑定源端日期，不能照抄 URL 路径日期。

其中 [金科环境 `688466.XSHG` 实施公告](https://static.cninfo.com.cn/finalpage/2023-07-11/1217263906.PDF)载明每股送红股 0.2 股、现金红利 0 元，并说明个人股东及证券投资基金的税额按持股期限在转让时扣收，QFII、沪股通等另有不同扣缴口径。当前 v4 账户[仅按输入的税后现金与股票数量入账](subsystems/portfolio-backtest-risk-execution.md)，不计算送红股后的出售税负；v4 离线发布器现对任何正送红股成分在发布前拒绝，包括现金字段明确为零和 review v4 拟作零现金决定两种情况；正股票总数若无法由送股/转增分项完全解释，也拒绝，防止未知送股成分绕过税务门禁。该键须先确定模拟账户的投资者税务身份与计提规则，或按明确批准的排除口径处理，然后才可用于同成本年度比较。

## 五个配股候选的发行人结果公告

2026-11-25 对既有 TDX 回溯报告中的五个配股候选逐项取得发行人披露主机上的**发行结果公告原始 PDF**，核对公告载明发行成功、除权基准日与 TDX 候选日期相同；五个标的均在年度预测样本的证券集合中。原始 CNINFO 查询响应、五份 PDF 字节与摘录分别保存在 gitignored 的 `data/trading-grade-history/reports/history-annual-rights-issuer-{query,result,crosscheck}-20261125.json` 及其 `sources/`；交叉报告 SHA-256 为 `77ba25dc3f119d6f63a0b827b1b737139d83f2fc414845543dc951a7121202a6`。该轮只验证**这五个已观察键**，当时尚未证明窗口内不存在其他配股。

2026-11-28 新增 `scripts/audit_annual_rights_coverage.py`，对缓存的上交所和深交所 2023 年统计年鉴正文及 PDF 逐字节校验。年鉴“上市公司配股”完整年度表在上交所给出 `600081/600459/601916` 三个除权日、深交所给出 `300475/000049` 两个除权日；五个代码、除权日与 TDX 候选集合完全相同，且五份发行人发行结果公告也逐键相同。因此 **2022-12-22～2023-12-29 的完整窗口配股集合已由两个独立官方年鉴截面与 TDX/发行人结果三方交叉证明**。正文 SHA-256 分别为 `15bdb2e2daa044fc88a6856436a30077001f673b926c7151dcf4fd199f6108e0`、`2b44d938e8f11cd22d101a513a5753dd4ed49020786e3a9daef6702b9e0549ab`，PDF SHA-256 分别为 `f1bdf5dca340c85a475f9131e501d16057ccc2ade03347e0a995bf45b552c023`、`954a719859b3767ffa3ed4d1ca3b50803549bcaca6366925a194d27f12be0bb4`。报告 `data/trading-grade-history/reports/history-annual-rights-complete-coverage-v2-20261128.json` SHA-256 为 `ff16ac2ed12ebc35774fdb57b98ec079f30b4f850491c3a3a6d7a96d29ff2e29`，内部摘要 `393b087ad24d347b94e93107f62d0178e90fa6ca80ea00ab3a44175b508fc5e3`，明确 `complete_window_rights_coverage_verified=true`、`issuer_result_notice_coverage_verified=true`、`historical_open_visibility_verified=false`。年度年鉴证明发行集合，不证明 09:00 前可见，也不能作为配股参与收益；事件面板仍按既定全窗口排除口径处理。

| 标的 / 除权日 | 发行人原始结果公告 | 来源侧核对 |
| --- | --- | --- |
| `600459.XSHG` / 2022-12-22 | [贵研铂业](https://static.cninfo.com.cn/finalpage/2022-12-22/1215418022.PDF) | 成功；除权日为 12 月 22 日 |
| `300475.XSHE` / 2023-02-16 | [香农芯创](https://static.cninfo.com.cn/finalpage/2023-02-16/1215872821.PDF) | 成功；除权日为 2 月 16 日 |
| `601916.XSHG` / 2023-06-27 | [浙商银行](https://static.cninfo.com.cn/finalpage/2023-06-27/1217140784.PDF) | 成功；除权日为 6 月 27 日 |
| `600081.XSHG` / 2023-08-10 | [东风科技](https://static.cninfo.com.cn/finalpage/2023-08-10/1217501773.PDF) | 成功；除权日为 8 月 10 日 |
| `000049.XSHE` / 2023-12-08 | [德赛电池](https://static.cninfo.com.cn/finalpage/2023-12-08/1218545401.PDF) | 成功；除权日为 12 月 8 日 |

发行成功后的实际配股比例可能低于方案比例。例如香农芯创公告称方案每 10 股配 1 股，但实际除权参考比例为每 10 股约 0.894423 股；德赛电池方案每 10 股配 3 股，实际约 2.847542 股。不能把 TDX 方案比例直接当作除权参考比例。结果公告与除权日同日，路径日期和当前取得的 PDF 不能证明历史开盘前已可见；五键仍须纳入完整窗口配股排除评审，明确未来信息局限。[香农芯创结果公告](https://static.cninfo.com.cn/finalpage/2023-02-16/1215872821.PDF)、[德赛电池结果公告](https://static.cninfo.com.cn/finalpage/2023-12-08/1218545401.PDF)分别载有两种比例。

## 正送红股发行人面值证据

2026-11-26 以境内个人普通 A 股账户为目标，对分红税输入审计中的 39 个正送红股源键继续寻找发行人原文。首轮混合搜索有跨证券混入及分页截断，精确查询改用巨潮官方 A 股代码表的 `代码,机构 ID` 身份，按实施公告日前后四日逐证券查询并保存响应页。**34 个沪深 A 股键**均定位到唯一匹配的实施公告 PDF，包含标题写作“分红派息实施公告”的 `002300.XSHE`；PDF 均已保存并读回字节摘要。精确查询报告 `history-annual-bonus-exact-query-20261126.json`、PDF 交叉报告 `history-annual-bonus-a-share-issuer-crosscheck-20261126.json` 的 SHA-256 分别为 `1d122458201f3704da75bb8e05358041fbacc7b62457a082df8fc5880b6c37d5`、`dbd6d4a5c81ed742a29918eadb5324082c3065941deac88cfaa488a73a5ad851`，均在本机 gitignored 报告根。这只是公告发现，不表示完整经济或税务审核。

经 owning 读取各除权日 canonical-v2 行情，39 个原始源键中 **36 个当日有行情行**，`200771.XSHE`（B 股）及 `835185.XBSE`、`870199.XBSE`（北交所旧代码）无行；报告 `history-annual-bonus-canonical-scope-20261126.json` 的 SHA-256 为 `f96e37a3accd9a161610069615eba43145f1a999cac42bb0656079cf7ef13e81`。[北交所官方新旧代码对照](https://www.bse.cn/service/code_mapping.html)把 `835185/920185`、`870199/920199` 对应到同一发行人。[北交所代码切换通知](https://www.bse.cn/important_news/200026735.html)明确存量股票从 **2025-10-09** 起使用新代码，因此 2023 年 canonical 行情中的 `920185/920199` 是回溯统一的当前代码身份，不能表述为 2023 年实际交易代码；历史资格与公司行为连接需要版本化别名证据。此前的 `history-annual-bonus-bse-alias-20261126.json` 绑定两份官方页面字节、源记录 ID、canonical 行情范围与[倍益康 `920199.XBSE` 的北交所实施公告原件](https://www.bse.cn/disclosure/2023/2023-04-28/c490ae66ffa64bd3936a375357f02783.pdf)，SHA-256 为 `5e24b522c3a07db5b0533e7bdb185a63681c5bfb48cc3321f7e889386e3debac`。

新取得[贝特瑞 2023-05-22 实施公告原件](https://static.cninfo.com.cn/finalpage/2023-05-15/1216821032.PDF)：公告使用当年的 `835185` 证券代码，登记日 5 月 19 日、除权日 5 月 22 日，每 10 股送 5 股并派税前现金 3.5 元；字节 SHA-256 为 `e6ba374ffeebc2b7ca6966f8c747359be03399ca7fe36d2f3bceaa30c71971a7`。公告只实施一笔分派，支持将源端 `835185/920185` 两条同登记日、同除权日、同现金和送股比例记录视为**同一经济事件的旧新代码别名**；不能重复记两笔。新隔离报告 `history-annual-bonus-bse-issuer-addendum-20261126.json`（SHA-256 `d36b067f7777d4a8b00a889cece864a575e3090523f189cf0dc9a2bae511e7d9`）绑定原公告字节、两个源 ID、旧别名报告和回溯 canonical 代码。现在 **36/36 个当日有行情的送红股键都有发行人披露主机实施公告原件**。旧新代码的历史入样资格、来源优先级和 09:00 版本仍须治理；这些原件不证明窗口中其他公司行为完整。

四份发行人原文明确写出红股每股面值 **1 元**：[兖矿能源 `600188.XSHG`](https://static.cninfo.com.cn/finalpage/2023-07-10/1217254673.PDF)、[金石资源 `603505.XSHG`](https://static.cninfo.com.cn/finalpage/2023-06-07/1217002122.PDF)、[至纯科技 `603690.XSHG`](https://static.cninfo.com.cn/finalpage/2023-05-30/1216934319.PDF)、[金科环境 `688466.XSHG`](https://static.cninfo.com.cn/finalpage/2023-07-11/1217263906.PDF)。面值摘录报告 `history-annual-bonus-face-explicit-20261126.json`（SHA-256 `e744847a0d879a397db3075c7cef3ceaac5cdddb080391280e530f1dc61e54f4`）绑定这 **4 键**的源记录、原文和 PDF 字节。

另对 **11 个深市 A 股键及 2 个北交所键**，从发行人 PDF 提取境内个人持股一个月内每 10 股补税额，与当前源端税前现金及送红股数套用每股面值 1 元、税率 20% 后逐键交叉；13 键均在每 10 股 0.000001 元容差内一致。`002865.XSHE` 的公告补税额保留六位小数，反推每股面值约 `1.0000005024` 元，属于舍入量级。`920185.XBSE` 每 10 股税前现金 3.5 元、送 5 股、公告一个月内补税 1.7 元，与 `(3.5+5×1)×20%` 一致。隔离报告 `history-annual-bonus-tax-arithmetic-20261126.json`（SHA-256 `52efceb0e9df899e6b44d63147767254539e4e3ef39253f052a3d6bde0fac454`）逐键绑定源 ID、PDF 字节和税额摘录。这 **13 键是面值 1 元的回溯算术佐证，低于发行人直接声明级别**；另外 **19 键**尚无此类逐键面值佐证。全部 36 键仍须核对完整分派方案、回购基数、现金及送转比例，形成逐事件发行人税务评审。以上公告均为事后取得，不证明历史 09:00 可见，也不批准年度税务输入。

## 尚未通过的门槛

2026-11-26 发现同除权日的不同方案期次可能分散在不同公告分区。[兖矿能源 `600188.XSHG` 2023-07-17 实施公告](https://static.cninfo.com.cn/finalpage/2023-07-10/1217254673.PDF)载明每股现金 **4.30 元**，由年度 **3.07 元**和特别现金 **1.23 元**组成，并送红股 **0.5 股**；本地两个 owning-read 实施记录分别承载 3.07/0.5 与 1.23/0.0，旧版“只选最新公告分区”仅保留前者。原文 PDF 字节 SHA-256 为 `15feaa25f08f36c07f07c5830cc9f10745a7203bc515eabd77028f8cc451137f`。新版只读审计 `data/trading-grade-history/reports/dividend-tax-input-audit-v4-20261126.json`（SHA-256 `4365d35e4436852b84bd9199b9722135bf30d17bb766331cf206dfd33977fd98`）在既有 4,034 个键中列出 4 个不同方案期次的同日键：`600188.XSHG`、`600600.XSHG`、`601828.XSHG`、`301381.XSHE`；2022-07-14 的 `600188.XSHG` 也有两个不同期次，但在本报告的 2022-12-22 起除权窗口外。旧评审继续提前拒绝这些键；新版 review v5 / event panel v7 已支持逐键绑定全部来源 ID 和发行人原文后归并，真实整窗口评审尚未签发。


四份发行人实施公告的逐键回溯比对另存 `data/trading-grade-history/reports/history-cross-announcement-issuer-audit-20261126.json`（SHA-256 `5da17e5d627d07c8c25d27e59623f9e0a7ca0d8fc61d862fed74b32370358da3`），绑定每条 `DividendEventStore` 来源记录 ID、分区代次、事件字节摘要及公告 PDF 字节。[青岛啤酒 `600600.XSHG`](https://static.cninfo.com.cn/finalpage/2023-07-07/1217228358.PDF) 的每股 1.80 元已包括 0.50 元特别红利，不能再叠加；[赛维时代 `301381.XSHE`](https://static.cninfo.com.cn/finalpage/2023-11-22/1218392266.PDF) 只实施一笔每股 0.25 元特别分红，来源的两条 0.25 元不能相加。[美凯龙 `601828.XSHG`](https://static.cninfo.com.cn/finalpage/2023-07-18/1217315307.PDF) 的境内个人 A 股股东每股实际获现金 0.08 元，而两条来源记录均写 0.046 元；这不是可通过来源求和得到的金额，必须用发行人原文裁决。以上均为事后取得的原文和合成链验证，尚不证明当年开盘前可见、完整窗口来源质量或独立经济批准。

- 余下 59 个 TDX 数值一致键虽均已取得披露主机或指定报纸实施文本，仍须逐项裁定经济含义，尤其是 31 份未命中明确零现金文本的完整方案、12 个非零回购专户排除、`688466` 送红股税务及实际登记股东的获配比例；不得仅凭 TDX 数值一致签发 review v4 决定。
- 在该次审计时，20 个不向原持有人分配的重整候选与 `002021` 混合重整候选尚须与完整窗口评审文档及事件面板逐事件绑定；五个配股键的完整集合当时仍待全窗口排除，现金分红、同日多记录和因子微小变化也各有待审项。本节下文记录随后形成的真实 v5 诊断面板。

2026-11-28 的后续发布已把上述缺口推进为真实诊断制品：review v5 绑定 21 个特殊重整、59 个普通送转零现金、4 个跨公告发行人总额、5 个配股排除和 `domestic_individual_ordinary_a_share` 账户口径；canonical 窗口发布为 corporate-action dataset v7，代次 `e85328a8836dd1d6ec80711c63db6fcb389157578ddb0bdabc816d493e3c472f`、数据摘要 `0c23f7f8dfb6195639397ca81cdf21831ec99f7cc174b6c4c126cd452f0cf9f8`。面板范围限定到 CSI-All 窗口并集，B 股在境内个人 A 股结算路径前排除，包含 3,393 个分红事件。逐事件 tax-review v1 覆盖全部事件，3338 个有正现金、33 个有正红股，审查 SHA-256 `500e9f93ee74b196aa67e5f6ca933c328c537eb10fe7a8947d5f83ab351fdc02`。正红股面值采用 A 股每股 1 元的账户模型声明；公告筛选、金额机械绑定和 owning readback 仍不是独立税务批准，历史 09:00 可见性继续为 false。
- 旧年度 canonical、预测和样本是测试密钥回溯诊断。历史供应商版本、开盘前可见性、独立质量批准、同成本连续账户及可执行收益比较均未由本次交叉核验取得。

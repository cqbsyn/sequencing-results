# 运行与验证

首版在同一台 Windows 电脑上使用 Python 3.12。Codex 与 WorkBuddy 都指向同一个 `--root`，处理记录由根目录下的 `.sequencing-results.sqlite3` 保存。两个邮箱收到的同一订单同轮次 ZIP 内容相同时共用归档。两边切换使用时只启用一个定时入口。

在 Skill 目录运行以下命令。示例的根目录和文件以实际环境为准。

```powershell
python -m pip install -r requirements.txt
python scripts/intake.py --root 'D:/测序回放测试' replay '结果.eml' '本次结果.zip' --mapping '送样表.xlsx'
python scripts/intake.py --root 'D:/测序回放测试' retry TSS20261118-0755-02026 --mapping '更新的送样表.xlsx'
python scripts/intake.py --root 'D:/测序回放测试' retry-all
python scripts/intake.py --root 'D:/测序回放测试' quality TSS20261118-0755-02026 '第1次结果.zip'
python scripts/intake.py --root 'D:/测序回放测试' compare TSS20261118-0755-02026 --review '人工复核表.xlsx'
python scripts/intake.py --root 'D:/测序回放测试' collect TSS20261118-0755-02026 '第1次结果.zip'
python scripts/intake.py --root 'D:/测序回放测试' draft TSS20261118-0755-02026 '第1次结果.zip'
```

`replay` 核对邮件的发件人、正式结果主题、订单号和本次 ZIP 链接文字。归档时会验证 ZIP 内容。每次只把 ZIP 里实际出现的样品加入该批结果。送样表可以用 `--mapping` 指定，或放到已归档订单的 `送样表` 子目录。若有唯一一份覆盖全部已到样品的映射表，程序会绑定它。绑定以后可以编辑同一文件，定时检查和手动重跑都会重新读取。

草稿只从指定批次且处理状态是「待回复」的行读取。发件前可预览订单下的 `回复草稿` 文件夹。人工发出邮件后，把相应行更新为「已回复」。

`compare` 在「比对」页追加自动判断列，并保留人工备注。默认用最早的连续 10 个 Q20 碱基定起点，用最后的连续 40 个 Q20 碱基定终点。从终点向内检查 220 bp，在窗口内最靠前的连续至少 2 bp 且含 Q≤10 的低质量段之前裁尾。两端 50 bp 按读段外边界计算。参考标记外的原有骨架用于核对载体，结果「仅匹配骨架」表示读段证据支持骨架。自动判断的匹配下限为 30 个高质量匹配位点和 90% 一致性，当前用于样例复核。

指定 `--review` 时，数字坐标取自「人工复核」页。能读取明确起止位置，包括「可以用 847」这类写法。「800 多」等近似说法按未填写边界处理。只有样品唯一对应一条峰图时才按样品号自动套用人工坐标。

`collect` 读取「比对」页的「峰图文件」和「可信比对」。峰图文件填归档 ZIP 中的原始文件名，相应的「可信比对」填「是」。多个文件名可分行填写。已存在于目标批次目录的文件会跳过。

## 连接 Gmail

按照 [Google Gmail 快速开始](https://developers.google.com/workspace/gmail/api/quickstart/python) 获取桌面客户端凭证。凭证和令牌放在本机用户可读写的位置，单独配置路径。

```powershell
python scripts/intake.py --root 'D:/测序' scan-gmail --credentials 'C:/私有配置/client.json' --token 'C:/私有配置/token.json' --after 2026-11-18 --authorize
```

`--after` 按北京时间解释，首次联调设置成你希望回查的起始日期。首次授权可以加 `--authorize`，定时任务使用已授权的令牌。额外的测序服务下载域名若已核验，可用 `--download-host` 指定。下载失败时程序保留错误信息，下一次检查可再试。

新订单没有已绑定的送样表时，程序查询送样日期及之前两天发给测序公司的 Excel 附件。仅当其中一份能唯一覆盖所有当前样品时自动绑定，并保存在订单的 `送样表` 目录。已有绑定表后，同单补发沿用它。

## WorkBuddy 连接 QQ 邮箱

在 WorkBuddy 桌面端按官方 QQ 邮箱连接器的说明完成扫码授权。通过连接器搜索正式结果邮件并读取原文。把 `sender`、`subject`、`message_id` 和 `body_html` 保存在临时 JSON 中。如果连接器提供正文文本，改用 `body_text`、`download_url` 和 `samples` 数组。链接必须来自该封邮件的「本次结果」，样品名照原信读取。可选 `internet_message_id` 保留原始邮件头用于关联回复。

```powershell
python scripts/intake.py --root 'D:/测序' import-qq 'qq-result.json'
```

已有 ZIP 时可补 `--archive` 指定本地文件。送样表在本机可通过 `--mapping` 指定。确切字段可见性和结果链接下载需在实际 WorkBuddy 连接器中验证。

## Windows 定时与迁移验收

使用 `scripts/windows-scan.ps1` 作为 Windows 任务计划程序的动作，按北京时间在 09:00、12:00、15:00、18:00、22:00 触发。桌面提醒需要任务运行在当前登录的交互会话。参数 `-PythonExe` 指向双方可访问的 Python；其余参数与 Gmail 扫描对应。

1. 在 WorkBuddy 桌面版进入「专家·技能·连接器 → 技能 → 添加技能 → 上传技能」，导入 `sequencing-results.zip`。按客户端提示也可以选择包内完整的 `sequencing-results` 文件夹。[技能导入说明](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Skills-Market)
2. 在「连接器」里添加 QQ 邮箱并用 QQ 邮箱 App 扫码授权。新建本地任务时启用该连接器。[QQ 邮箱授权说明](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector)
3. 让 WorkBuddy 使用本机 Python 3.12 和该 Skill 中的 `requirements.txt`。在迁移这台电脑时，两边使用同一个 `D:/测序` 根目录，让归档和 SQLite 记录原地接续。
4. 先用同一个测试目录运行 `replay`，再切换客户端重放同一批，检查新增记录为 0。再用一封可访问的 QQ 邮件验收 `import-qq` 下载和本地处理。

由 WorkBuddy 收件时，在 WorkBuddy 端按相同五个时间点运行 QQ 邮箱入口，并使用同一根目录。WorkBuddy 的定时连接器与通知需要实际测试。

## 首轮验收范围

本地回放覆盖归档、参考映射、结果表更新、峰图比较、可信文件复制和人工确认后的草稿。实际补发多读段冲突和错放案例仍需更多样例验收。QQ 登录授权、桌面提醒和 WorkBuddy 实际导入需要在目标电脑联调。

## v1.0 比对规则

- 对于有对应上限的参考，试跑起点超过上限时进入人工复核。基因起点需与参考一致。
- 目标区内连续最多 3 bp、每个位点至少 Q12 且可定位、与参考一致的低质量段计入匹配。
- 其余可定位且与参考一致的低质量缺口，按每条读段在目标区内的参考坐标去重累计。0–3 个记录为未覆盖，4–5 个另行提醒，6 个及以上待复核。定位不清或与参考不一致时人工复核。
- 基因起点、匹配长度及加测质量分级记在「比对」页。600 bp 用作匹配长度对照。

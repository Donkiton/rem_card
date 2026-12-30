<p align="center">
  <a href="architecture.ru.md"><kbd>Русский</kbd></a>
  <a href="architecture.en.md"><kbd>English</kbd></a>
  <a href="architecture.zh-CN.md"><kbd><strong>中文（简体）</strong> ✓</kbd></a>
  <a href="architecture.ja.md"><kbd>日本語</kbd></a>
  <a href="architecture.de.md"><kbd>Deutsch</kbd></a>
</p>

<p align="center">
  <a href="../../README.zh-CN.md">← README</a> ·
  <a href="features.zh-CN.md">功能</a> ·
  <a href="setup.zh-CN.md">启动</a>
</p>

# 架构与同步

## 协同工作架构

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><img src="../assets/readme/remcard-workflow.zh-CN.svg" width="100%" alt="医生、护士和手术室通过共享数据文件夹协作，使用医疗数据库、设置与备份"></a>
</p>

RemCard 是基于 <strong>PySide6</strong> 的桌面应用，使用共享数据文件夹。工作站常规使用不需要单独的 Web 服务器。应用分层为<strong>界面 → 服务 → DAO → SQLite</strong>。

### 联网模式下的医生和护士工作站

1. <strong>保存。</strong> RemCard 先将临床操作指令写入当前电脑上受保护的本地日志，再在后台将其应用到共享数据库。数据变更和带有指令 ID 的回执在同一事务中写入。只有 `COMMIT` 成功后，才能确认保存完成。
2. <strong>更新其他工作站。</strong> 触发器在同一事务中将通知写入 `change_log`。`DataUpdateMonitor` 检测变更，`SyncCoordinator` 使过期数据失效，随后工作站重新读取所需快照。计算机之间不传输缓存文件。
3. <strong>快速读取。</strong> `ReadCoordinator`、快照和本地缓存加快显示。首次本地副本通过 SQLite Backup API 创建，之后将少量变更应用于另一个本地候选副本。候选副本通过检查后，以原子方式替换旧副本；超出限制或不兼容时，执行完整复制。副本仅用于读取。如果其版本低于所需版本，读取将切换至中央数据库。中央数据库完成 `COMMIT` 后的记录始终是临床数据的权威来源。副本连续三次更新失败后，RemCard 会显示警告。数据库繁忙引起的正常延迟不计入失败次数。
4. <strong>响应速度。</strong> 快照加载、网络写入、分析和 PDF 生成均使用后台任务。延迟返回的结果在应用于当前打开的患者或所选时段前会经过检查。
5. <strong>恢复。</strong> 下次登录时，RemCard 会将未完成的指令与共享数据库中的回执进行核对。如果保存成功后未收到响应，回执可防止重复写入。详见[故障恢复步骤](../exit_recovery.md)（俄语）。

在[重症监护病区应急模式](../emergency_runbook.md)下，医生和护士使用独立的本地数据库，确认后再转移数据。[手术室](../operblock-local-first.md)始终在当前电脑上记录手术过程。释放手术台后，系统会在后台将已结束的病例传送到共享档案库。

### 实现位置

| 目录 | 职责 |
| --- | --- |
| [`ui/`](../../ui/) | 医生与护士工作界面、手术室、患者记录各区、归档、医疗操作和界面设置。 |
| [`services/`](../../services/) | 应用操作、计算、液体平衡、营养，以及读取与同步协调。 |
| [`services/analytics/`](../../services/analytics/) | 指标注册表、数据选取、队列、比较、统计与图表数据。 |
| [`data/`](../../data/) | DAO、模型、基础数据目录和独立设置数据库。 |
| [`app/`](../../app/) | 启动与角色、路径、SQLite 基础设施、副本、备份、应急模式、日志与更新。 |
| [`scripts/`](../../scripts/), [`tests/`](../../tests/) | 构建与发布、CI、质量检查、自动化测试和安全性场景。 |

详细的[权威数据源与同步契约](../source_of_truth_and_sync_contract.md)说明了事务边界、副本时效和缓存规则。

## 交互式架构图

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><strong>打开 RemCard 交互式架构图 →</strong></a><br>
  <sub>26 个主要模块 · 54 条已验证的关系 · 8 条端到端流程</sub>
</p>

选择流程即可跟踪医生保存医嘱、护士记录执行情况或故障后核对回执的过程。其他流程展示了第二台电脑如何更新数据，以及如何传送已结束的手术病例。架构图以 2026 年 9 月 23 日的快照为基础，根据 5.3.2 版代码更新了相关流程。点击模块可查看关联、源文件和测试。

架构图完全在浏览器中运行，不向外部服务器发送数据。可核验的原始数据见 [`codemap.json`](../codemap/codemap.json)，独立 HTML 版本见 [`codemap.html`](../codemap/codemap.html)。

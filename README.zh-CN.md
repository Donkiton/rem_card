<p align="center">
  <a href="README.md"><kbd>Русский</kbd></a>
  <a href="README.en.md"><kbd>English</kbd></a>
  <a href="README.zh-CN.md"><kbd><strong>中文（简体）</strong> ✓</kbd></a>
  <a href="README.ja.md"><kbd>日本語</kbd></a>
  <a href="README.de.md"><kbd>Deutsch</kbd></a>
</p>

<p align="center">
  <img src="docs/assets/readme/remcard-hero.zh-CN.svg" width="100%" alt="RemCard ICU — 重症监护室与手术室共享患者记录，覆盖 08:00 至次日 08:00">
</p>

<p align="center">
  <strong>面向重症监护室与手术室的患者记录和班次协作。</strong><br>
  一个 Windows 应用，供医生、护士、择期手术与急诊手术团队使用。
</p>

<p align="center">
  <a href="https://github.com/Donkiton/rem_card/releases/tag/v5.3.2">v5.3.2</a> · Windows · CPython 3.15.3 x64 (GIL) · PySide6 · SQLite<br>
  <a href="https://github.com/Donkiton/rem_card/releases">发布版本</a> ·
  <a href="#进一步了解">使用文档</a> ·
  <a href="https://donkiton.github.io/rem_site/zh-CN/">项目网站</a> ·
  <a href="LICENSE">许可证</a>
</p>

> [!WARNING]
> **实验性软件，并非医疗器械。** 临床使用前，必须进行独立的技术与临床验证、目标环境验收，并准备备用工作流程。

## 浏览界面

[打开适用于电脑的浏览器演示](https://donkiton.github.io/rem_site/zh-CN/demo/) — 使用虚构患者展示桌面版界面。请在电脑上打开：界面未针对手机适配。

演示患者 · **5.1.0** 版本截图 · 界面为俄语。展开分类即可查看图片。

<details>
<summary><strong>工作界面与角色选择</strong></summary>

[![医生、护士、择期手术室与急诊手术室工作界面](docs/assets/readme/remcard-roles-5-1.jpg)](docs/assets/readme/remcard-roles-5-1.jpg)

统一入口提供四种工作界面，支持浅色与深色主题。

</details>

<details>
<summary><strong>患者、床位与入院</strong></summary>

[![在院患者与患者记录入口](docs/assets/readme/remcard-patients-5-1.jpg)](docs/assets/readme/remcard-patients-5-1.jpg)

[![已占用与空闲床位，以及患者信息](docs/assets/readme/remcard-beds-5-1.jpg)](docs/assets/readme/remcard-beds-5-1.jpg)

查看床位状态、办理入院，并快速打开患者记录。

</details>

<details>
<summary><strong>医嘱与液体平衡</strong></summary>

[![每日医嘱与给药执行记录](docs/assets/readme/remcard-orders-5-1.jpg)](docs/assets/readme/remcard-orders-5-1.jpg)

[![液体入量、出量与每小时平衡](docs/assets/readme/remcard-balance-5-1.jpg)](docs/assets/readme/remcard-balance-5-1.jpg)

查看 08:00 至次日 08:00 班次的医嘱、执行标记与液体平衡。

</details>

## 功能概览

- **患者记录** — 医嘱与给药执行、生命体征、液体平衡、机械通气、营养、医疗操作与检验结果。
- **团队协作** — 医生与护士工作界面、择期与急诊手术室，以及重症监护室与手术室之间的患者交接。
- **医生和护士联网使用患者记录** — 工作站先将更改写入本地日志，共享数据库在后台确认写入。发生故障后，RemCard 会在下次登录时[核对未完成的操作](docs/guide/architecture.zh-CN.md)。
- **临床工具** — 输液、电解质与烧伤计算器，以及 PDF 报告。
- **归档与分析** — 患者与手术病例历史、筛选、比较和图表。

## 开始使用

<!-- remcard:release:start -->
[Windows 安装程序 5.3.2](https://github.com/Donkiton/rem_card/releases/download/v5.3.2/RemCard-Setup-5.3.2.exe) · [完整 ZIP 安装包 5.3.2](https://github.com/Donkiton/rem_card/releases/download/v5.3.2/RemCard_5.3.2_full.zip) · [文件 SHA-256 校验值](https://github.com/Donkiton/rem_card/releases/download/v5.3.2/SHA256SUMS.txt)

完整变更和更新要求见[版本 5.3.2 发布页](https://github.com/Donkiton/rem_card/releases/tag/v5.3.2)。
<!-- remcard:release:end -->

安装后启动 **`RemCard.exe`**。使用 ZIP 时，请解压包含 `_internal` 的完整分发文件夹。

从源码运行、选择数据文件夹和安装更新的步骤见[安装与维护指南](docs/guide/setup.zh-CN.md)。开发与测试必须使用独立的测试数据库。

## 进一步了解

| 指南 | 内容 |
| --- | --- |
| [功能](docs/guide/features.zh-CN.md) | 工作界面、撤销记录、液体平衡计算、营养与分析。 |
| [安装与维护](docs/guide/setup.zh-CN.md) | 从源码运行、安装、更新、数据安全与开发者检查。 |
| [架构](docs/guide/architecture.zh-CN.md) | 共享数据、同步与交互式代码架构图。 |

详细技术规程见[文档索引](docs/README.md)，其中的文档主要为俄语。

<p align="center">
  <a href="https://cliniciansthatcode.com/directory/#p-vadim-bityutsky"><img src="docs/assets/readme/clinicians-that-code-verified.svg" width="260" height="28" alt="RemCard 作者在 Clinicians That Code 目录中的条目"></a><br>
  <sub>作者与开发者：麻醉与重症医学医师 Vadim Bityutsky · <a href="mailto:menfise@mail.ru">联系作者</a></sub><br>
  <sub>AI 帮助我解决具体问题，并加快部分开发工作。</sub>
</p>

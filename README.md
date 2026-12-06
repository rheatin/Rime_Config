# ❄️ Rime_Config

<p align="center">
  <b>声明式跨平台 Rime 运维与配置库 · 白霜 / 雾凇底座 + 万象语言模型 + Rheatin Solarized 昼夜双主题</b><br>
  <i>Base &amp; Overlay + Lockfile 增量缓存 · 确定性 Git 透明加密 (AES-256-CTR + HMAC-SIV) · 单一统一入口 CLI · 零工作区污染</i>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Platform-macOS%20%7C%20Windows%20%7C%20Linux-brightgreen?style=flat-square" alt="Platform">
  <img src="https://img.shields.io/badge/Architecture-Declarative%20Base%20%2B%20Overlay-blue?style=flat-square" alt="Architecture">
  <img src="https://img.shields.io/badge/Model-Wanxiang%20LTS%20382MB-purple?style=flat-square" alt="Wanxiang LTS">
  <img src="https://img.shields.io/badge/Security-AES--256--CTR%20%2B%20HMAC--SIV-red?style=flat-square" alt="AES-256-CTR + HMAC-SIV">
  <img src="https://img.shields.io/badge/Theme-Rheatin%20Solarized-orange?style=flat-square" alt="Solarized">
</p>

---

## ⚠️ 使用前请先 Fork 本仓库 / Please Fork First

> **中文**：本仓库通过 Git 透明加密过滤器将您的个人短语、私密片段、个性化画像与跨端词频加密提交到 `origin main`。若直接克隆上游仓库，因无推送权限会导致同步失败。**请先点击右上角 `Fork` 到您的 GitHub 账号**，并将下方命令中的 `<YOUR_GITHUB_USERNAME>` 替换为您的用户名。
>
> **English**: This repository transparently encrypts your private phrases, snippets, profile, and userdb snapshots before pushing to `origin main`. Please **Fork this repository** to your own GitHub account first and replace `<YOUR_GITHUB_USERNAME>` in the commands below.

---

## 🏗️ 核心架构 / Core Architecture

### 1. Base & Overlay + Lockfile (`upstream.lock`)
- **上游版本锁定**：GitHub Actions（`.github/workflows/update-upstream.yml`）每周自动查询 `rime-frost`、`rime-ice`、万象 LTS 语言模型（`wanxiang-lts-zh-hans.gram`）与 MoeType 萌娘百科词库的最新 Commit 与 SHA-256，只更新一份轻量的 `upstream.lock`。
- **增量缓存与幂等对账**：本机引擎（`tools/rime_ctl.py`）将上游底座、大模型与去重后的 MoeType 产物缓存在系统缓存目录（macOS `~/Library/Caches/rime-config` / Windows `%LOCALAPPDATA%\rime-config\cache` / Linux `~/.cache/rime-config`），避免重复全量克隆与大文件拉取。
- **零仓库污染**：`default.custom.yaml`、`rime_frost.custom.yaml`、`rime_frost.extended.dict.yaml` 等方案渲染产物**只在运行时动态生成并直接写入 Rime 用户目录**，仓库根目录永远保持纯净；若内容哈希与编译产物未变化，`apply` 自动跳过重新部署。

### 2. 透明确定性 Git 加密 (`private/`)
- **确定性认证加密 (AES-256-CTR + HMAC-SIV)**：通过 `.gitattributes` 为 `private/**` 配置 `filter=rime-crypt` 与 `diff=rime-crypt`（由纯 Python 3 标准库 + OpenSSL 驱动，零第三方依赖）。
  - 相同明文永远产出完全一致的密文（头部标记 `RIMEENC1\n`），**未修改文件零 diff、零随机盐死循环提交**。
  - 暂存时若密钥缺失，`git-clean` **强制熔断失败（Fail-Closed）**，绝不允许明文隐私进入 Git 对象库。
  - `git diff` 经 `textconv` 自动渲染可读明文差异，同时仓库远端与 `.git` 对象库中 100% 存储密文。
- **系统级凭据保管**：运行 `init` 时只需输入一次同步密码，派生密钥直接存入 **macOS Keychain (`rime-config-crypt`) / Windows DPAPI (`.crypt_key.dpapi`) / Linux Secret Service**——**`0` 明文密码文件落盘**。

### 3. 清晰的数据权属与零冲突同步模型
`private/` 目录按职责严格分区，彻底消除多端互踩与旧短语回潮：
1. **`private/custom_phrase.txt`**：**macOS Send-Only（只读导出 iCloud `TextReplacements.db`）→ Windows / Linux Receive-Only（单向镜像应用）**。在 iPhone / iPad / Mac 系统设置中增删文本替换即全平台同步。
2. **`private/sync/<device_id>/`**：**按设备 ID 分区隔离的 Rime `userdb` 词频快照**。每台设备只写自己的目录、只读远端其它设备目录交由 Rime 原生词频同步合并，绝无二进制/文本冲突。
3. **`private/snippets.custom.yaml`、`private/profile.env`、`private/*.user.yaml`**：跨平台透明加密文本配置（个人私密片段、方案画像、前端样式个性化微调），支持直接编辑与可读 diff。

---

## 🚀 统一单一入口 CLI (`rime.sh` / `rime.ps1`)

### 全新设备一键安装 / One-Line Fresh Install

> 将 `<YOUR_GITHUB_USERNAME>` 替换为您 Fork 后的 GitHub 用户名（也可通过环境变量 `RIME_REPO_URL` 指定任意仓库地址）。

#### macOS (鼠须管 Squirrel) & Linux (Fcitx5-rime)
```bash
RIME_REPO_URL="https://github.com/<YOUR_GITHUB_USERNAME>/Rime_Config.git" \
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/<YOUR_GITHUB_USERNAME>/Rime_Config/main/rime.sh)"
```
（或直接运行 `curl -fsSL https://raw.githubusercontent.com/<YOUR_GITHUB_USERNAME>/Rime_Config/main/rime.sh | bash` 默认引导克隆并执行 `init`。）

#### Windows (小狼毫 Weasel)
在 PowerShell 中运行：
```powershell
$env:RIME_REPO_URL = "https://github.com/<YOUR_GITHUB_USERNAME>/Rime_Config.git"
irm https://raw.githubusercontent.com/<YOUR_GITHUB_USERNAME>/Rime_Config/main/rime.ps1 | iex
```

### 日常命令速查表 / Daily Commands Reference

| 命令 | 说明 | macOS / Linux | Windows (PowerShell) |
| :--- | :--- | :--- | :--- |
| **`init`** | 首次初始化/旧版升级：配置 Git 加密过滤器、解锁密钥、安装前端与字体、运行画像向导、注册后台同步并部署 | `./rime.sh init` | `.\rime.ps1 init` |
| **`apply`** | 基于 `upstream.lock` + `private/profile.env` 幂等对账并按需编译部署（加 `--force` / `-Force` 强制重编） | `./rime.sh apply` | `.\rime.ps1 apply` |
| **`sync`** | 双向增量加密同步（含文件锁与 15s 冷却保护，支持 `--auto` / `-Auto` 后台模式） | `./rime.sh sync` | `.\rime.ps1 sync` |
| **`status`** | 一键检查平台、画像、上游锁缓存命中、密钥/过滤器、守护任务与编译产物健康状态 | `./rime.sh status` | `.\rime.ps1 status` |
| **`update-lock`** | 手动查询上游最新 Commit 与 Release SHA-256 并刷新 `upstream.lock`（加 `--commit` 自动提交） | `./rime.sh update-lock` | `.\rime.ps1 update-lock` |
| **`init --reset-key`** | 清除本机缓存密钥并重新输入同步口令（自动试解密仓库密文校验） | `./rime.sh init --reset-key` | `.\rime.ps1 init -ResetKey` |

---

## 🔄 已部署旧版设备的平滑升级指南

如果您此前已在 macOS 或 Windows 上使用旧版脚本（`install.sh` / `sync.sh` / `vault.enc` / `sync_watcher.ps1`）完成部署，按以下两步即可**零数据丢失、无感切换**到新架构：

### macOS 旧设备升级
```bash
cd ~/Rime_Config
git pull --rebase origin main
./rime.sh init
```

### Windows 旧设备升级
```powershell
cd $HOME\Rime_Config
git pull --rebase origin main
.\rime.ps1 init
```

### 升级过程自动完成的操作
1. **凭据无感迁移与清理**：自动读取旧版 macOS Keychain（`rime-vault`）、Windows DPAPI（`.vault_pass.dpapi`）或遗留明文 `.vault_pass`，派生新密钥写入安全凭据库（`rime-config-crypt` / `.crypt_key.dpapi`），并**自动销毁旧明文 `.vault_pass`**。
2. **密文透明解锁**：配置本地 `.git/config` 过滤器并自动将 `private/**` 透明解密还原到工作区，保留全部个人词频、短语、私密片段与画像。
3. **本地大模型零流量复用**：若 Rime 用户目录中已存在与 `upstream.lock` SHA-256 一致的 `wanxiang-lts-zh-hans.gram`（~382MB），自动复用到本地缓存，无需重新下载。
4. **后台守护进程自动替换**：
   - **macOS**：自动卸载旧配置并重新注册新版 `~/Library/LaunchAgents/com.rheatin.rime.sync.plist`（指向 `rime.sh sync --auto`，仅监听本机 `sync/<device_id>` + 每小时定时拉取）。
   - **Windows**：自动终止并清理旧版 `sync_watcher.ps1` 与启动目录 `RimeSyncWatcher.vbs/.lnk`，注册干净的 `RimeConfigPullSync`（每小时）与 `RimeConfigLogonSync`（登录时）计划任务。

---

## ⌨️ 效率特性与打字速查 / Features & Cheat Sheet

- 🧠 **万象语言模型 (Wanxiang LTS)** + ❄️ **白霜 / 雾凇双底座可选** + 🌸 **MoeType 萌娘百科自动去重**
- 🎨 **Rheatin Solarized 昼夜双主题自适应**（浅色暖象牙白 / 深色毛玻璃深青墨）+ 📐 **盘古之白自动微间距**
- 🪟 **分应用中英文智能隔离**（终端与 IDE 强制英文、聊天软件自动中文；支持 `./tools/New-AppOptions.sh` / `tools\New-AppOptions.ps1` 一键增补）

| 引导前缀 | 功能说明 | 输入示例 | 输出结果 |
| :--- | :--- | :--- | :--- |
| `u` | **部件拆字反查** | `uhuohuohuo` / `uriri` / `uriumu` | `焱` / `晶` / `森` |
| `v` | **正统 `v` 模式符号** | `vfh` / `vjt` / `vdw` / `vhelp` | 符号 / 箭头 / 单位 / 符号总表 |
| `/` | **Snippets 片段展开** | `/sh` / `/git` / `/diff` / `/176` | 代码模板与 `private/snippets.custom.yaml` 私密短语 |
| `date` / `time` | **日期与当前时间** | `date` / `time` | `2026-12-06` / `19:20:30` |
| `ts` / `uuid` | **时间戳与 UUID v4** | `ts` / `uuid` | 10 位/13 位时间戳 / 随机 UUID |
| `R` | **金额与数字大写** | `R1234.56` | `壹仟贰佰叁拾肆元伍角陆分` |

---

## 📂 仓库结构 / Repository Structure

```text
.
├── rime.sh                          # 🍎🐧 macOS / Linux 统一薄入口与远程引导脚本
├── rime.ps1                         # 🪟 Windows PowerShell 统一薄入口与远程引导脚本
├── upstream.lock                    # 📌 上游底座与二进制资源版本/SHA-256 锁文件
├── .gitattributes                   # 🔒 为 private/** 绑定 filter=rime-crypt 透明确定性加密
├── .gitignore                       # 🧹 屏蔽根目录运行时产物与本机密钥，保持仓库纯净
├── .github/
│   └── workflows/
│       └── update-upstream.yml      # 🤖 GitHub Actions 每周自动刷新 upstream.lock
├── tools/
│   ├── rime_ctl.py                  # ⚙️ 跨平台声明式运维、加密过滤器与同步引擎核心
│   ├── rime_generator.py            # 🧩 基于画像动态渲染方案与聚合词库的纯函数引擎
│   ├── New-AppOptions.sh            # 🍎 macOS 扫描并合并 squirrel app_options 工具
│   └── New-AppOptions.ps1           # 🪟 Windows 扫描并生成 weasel app_options 工具
├── private/                         # 🔐 端到端加密追踪目录（远端全密文，本机解锁后明文）
│   ├── profile.env                  #    个人框架/方案/模型/词库偏好画像
│   ├── custom_phrase.txt            #    iCloud 文本替换镜像（macOS Send-Only）
│   ├── snippets.custom.yaml         #    个人私密代码与数字快捷片段
│   ├── *.user.yaml                  #    （可选）个人前端外观微调覆写
│   └── sync/<device_id>/            #    按设备 ID 隔离的 Rime userdb 词频快照
├── lua/                             # 🌙 自定义 Lua 滤镜与翻译器
│   ├── cn_en_spacer.lua             #    盘古之白中英文/数字自动空格
│   ├── convert_ar_num_to_zh.lua     #    R 前缀金额与数字大写转换
│   ├── date_translator.lua          #    日期、时间与时间戳翻译器
│   ├── snippets.lua                 #    Snippets 多行 YAML 片段引擎
│   └── uuid.lua                     #    随机 UUID v4 生成器
├── fonts/                           # 🔤 思源宋体 Heavy & Symbols Nerd Font 字体库
├── docs/
│   └── 分应用中英文切换.md           # 📖 Weasel 与 Squirrel 分应用中英切换原理解析
├── squirrel.custom.yaml             # 🍎 鼠须管外观、分应用中英与 Solarized 配色
├── weasel.custom.yaml               # 🪟 小狼毫外观、分应用中英与 Solarized 配色
├── rime_frost_aux.schema.yaml       # ❄️ 白霜辅助反查方案覆写
├── rime_frost_aux.dict.yaml         # ❄️ 白霜辅助反查词库覆写
├── snippets.yaml                    # 📋 公共通用 Snippets 片段库
├── symbols_v.yaml                   # 🔣 正统 v 模式符号映射表
├── com.rheatin.rime.sync.plist      # ⚡ macOS launchd 定时拉取与本机词频监听模板
├── .rime_profile.example            # 📄 画像配置公开模板
├── custom_phrase.example.txt        # 📄 自定义短语公开模板
├── snippets.custom.example.yaml     # 📄 私密片段公开模板
├── squirrel.user.example.yaml       # 📄 鼠须管个人微调公开模板
├── weasel.user.example.yaml         # 📄 小狼毫个人微调公开模板
└── README.md
```

---

## 📄 开源许可证 / License

基于 [MIT License](LICENSE) 开源发布。词库与语言模型版权归各自上游项目所有（`rime-frost`、`rime-ice`、`rime-wanxiang-data`、`MoeType`）。

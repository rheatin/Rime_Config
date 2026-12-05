#!/usr/bin/env bash
# ==============================================================================
# Rime 用户词频与自造词一键/自动同步备份脚本 (支持交互式密码与 AES-256 隐私加密)
# ==============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[0;33m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RIME_DIR="$HOME/Library/Rime"
[ "$(uname -s)" = "Linux" ] && RIME_DIR="$HOME/.local/share/rime"

IS_AUTO=false
RESET_PASS=false
FORCE_PUSH=false
PULL_FORCE=false
RESTORE_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --auto)
      IS_AUTO=true
      shift
      ;;
    --reset-pass)
      RESET_PASS=true
      shift
      ;;
    --force-push|--restore-to-cloud)
      FORCE_PUSH=true
      shift
      ;;
    --pull-force|--restore-from-cloud)
      PULL_FORCE=true
      shift
      ;;
    --restore)
      RESTORE_FILE="$2"
      FORCE_PUSH=true
      shift 2
      ;;
    -h|--help)
      echo "用法: ./sync.sh [选项]"
      echo "  (无参数)               常规日常同步 (自动 Git 三路合并)"
      echo "  --restore <文件路径>   指定一个 YAML 或 TXT 文件，完全覆盖本地并强制推送到云端"
      echo "  --force-push           以当前本地内容为绝对权威，跳过合并直接覆盖云端"
      echo "  --pull-force           以云端版本为绝对权威，放弃本地修改完全重置本地"
      echo "  --reset-pass           重置本地存储的加密同步密码"
      exit 0
      ;;
    *)
      shift
      ;;
  esac
done

# 发送系统通知 (macOS / Linux)
notify_user() {
  local title="${1:-Rime 词频同步}"
  local subtitle="$2"
  local message="$3"
  if [ "$(uname -s)" = "Darwin" ]; then
    if [ -n "$subtitle" ]; then
      osascript -e "display notification \"$message\" with title \"$title\" subtitle \"$subtitle\"" 2>/dev/null || true
    else
      osascript -e "display notification \"$message\" with title \"$title\"" 2>/dev/null || true
    fi
  elif [ "$(uname -s)" = "Linux" ] && command -v notify-send >/dev/null 2>&1; then
    notify-send "$title" "$message" 2>/dev/null || true
  fi
}

# 获取用户同步口令（支持交互输入、系统钥匙串记忆与免输）
get_vault_pass() {
  # 1. 优先从环境变量读取
  if [ -n "$RIME_VAULT_PASS" ]; then
    echo "$RIME_VAULT_PASS"
    return 0
  fi

  # 2. 如果请求重置密码，清除本地缓存
  if [ "$RESET_PASS" = true ]; then
    if [ "$(uname -s)" = "Darwin" ]; then
      security delete-generic-password -s "rime-vault" 2>/dev/null || true
    fi
    rm -f "$RIME_DIR/.vault_pass" 2>/dev/null || true
  else
    # 尝试从 macOS 原生钥匙串读取
    if [ "$(uname -s)" = "Darwin" ]; then
      local KC_PASS
      KC_PASS=$(security find-generic-password -s "rime-vault" -w 2>/dev/null || true)
      if [ -n "$KC_PASS" ]; then
        echo "$KC_PASS"
        return 0
      fi
    fi

    # 尝试从本地受保护文件读取
    if [ -f "$RIME_DIR/.vault_pass" ] && [ -s "$RIME_DIR/.vault_pass" ]; then
      cat "$RIME_DIR/.vault_pass"
      return 0
    fi
  fi

  # 3. 后台无感自动模式下，无法弹出交互输入
  if [ "$IS_AUTO" = true ] || [ ! -t 0 ]; then
    return 1
  fi

  # 4. 交互式提示用户输入密码 (支持二次确认防输错)
  local INPUT_PASS=""
  local CONFIRM_PASS=""
  while true; do
    echo "" >&2
    echo -e "${BLUE}====================================================${NC}" >&2
    echo -e "${YELLOW}🔒 Rime 隐私数据加密同步 (首次配置 / 密码验证)${NC}" >&2
    echo -e "请输入你的同步密码 (Windows 与 Mac 端输入相同密码即可自动互通)：" >&2
    read -s -p "🔑 请输入密码: " INPUT_PASS >&2
    echo "" >&2
    if [ -z "$INPUT_PASS" ]; then
      echo -e "${YELLOW}⚠️ 未输入密码，本次跳过加密隐私数据同步。${NC}" >&2
      return 1
    fi

    read -s -p "🔑 请再次输入密码以确认: " CONFIRM_PASS >&2
    echo "" >&2

    if [ "$INPUT_PASS" = "$CONFIRM_PASS" ]; then
      echo -e "${GREEN}✅ 两次密码输入一致！${NC}" >&2
      break
    else
      echo -e "${RED}❌ 两次输入的密码不一致，请重新输入！${NC}" >&2
    fi
  done

  # 询问是否记住密码
  read -p "是否记住该密码（下次同步免输入，将安全存入系统钥匙串）[Y/n]? " REMEMBER >&2
  REMEMBER=${REMEMBER:-Y}
  if [[ "$REMEMBER" =~ ^[Yy]$ ]]; then
    if [ "$(uname -s)" = "Darwin" ]; then
      security add-generic-password -s "rime-vault" -a "$USER" -w "$INPUT_PASS" -U 2>/dev/null || true
    fi
    echo "$INPUT_PASS" > "$RIME_DIR/.vault_pass"
    chmod 600 "$RIME_DIR/.vault_pass" 2>/dev/null || true
    echo -e "${GREEN}✅ 密码已安全存储到系统钥匙串，后续同步将全自动免密！${NC}" >&2
  fi
  echo -e "${BLUE}====================================================${NC}" >&2
  echo "" >&2

  echo "$INPUT_PASS"
  return 0
}

# 0. 恢复与强制推流模式处理 (必须在 git pull 和远端解密之前执行)
if [ -n "$RESTORE_FILE" ]; then
  if [ ! -f "$RESTORE_FILE" ]; then
    echo -e "${RED}❌ 错误：指定的恢复文件不存在: $RESTORE_FILE${NC}"
    exit 1
  fi
  echo -e "${YELLOW}🚨 恢复模式：正在使用指定文件覆盖本地并强制推送到云端: $RESTORE_FILE${NC}"
  mkdir -p "$RIME_DIR/.vault_base"
  if [[ "$RESTORE_FILE" == *.yaml ]] || [[ "$RESTORE_FILE" == *.yml ]]; then
    cp -f "$RESTORE_FILE" "$SCRIPT_DIR/snippets.custom.yaml"
    cp -f "$RESTORE_FILE" "$RIME_DIR/snippets.custom.yaml"
    cp -f "$RESTORE_FILE" "$RIME_DIR/.vault_base/snippets.custom.base.yaml"
    echo -e "${GREEN}✅ 已将指定文件加载为 snippets.custom.yaml 权威版本！${NC}"
  elif [[ "$RESTORE_FILE" == *.txt ]]; then
    cp -f "$RESTORE_FILE" "$SCRIPT_DIR/custom_phrase.txt"
    cp -f "$RESTORE_FILE" "$RIME_DIR/custom_phrase.txt"
    cp -f "$RESTORE_FILE" "$RIME_DIR/.vault_base/custom_phrase.base.txt"
    echo -e "${GREEN}✅ 已将指定文件加载为 custom_phrase.txt 权威版本！${NC}"
  fi
  FORCE_PUSH=true
fi

if [ "$FORCE_PUSH" = true ]; then
  echo -e "${YELLOW}🚨 强制推流模式：以当前本地文件为唯一权威，跳过合并直接覆盖云端！${NC}"
  mkdir -p "$RIME_DIR/.vault_base"
  [ -f "$RIME_DIR/snippets.custom.yaml" ] && cp -f "$RIME_DIR/snippets.custom.yaml" "$RIME_DIR/.vault_base/snippets.custom.base.yaml"
  [ -f "$RIME_DIR/custom_phrase.txt" ] && cp -f "$RIME_DIR/custom_phrase.txt" "$RIME_DIR/.vault_base/custom_phrase.base.txt"
  [ -f "$RIME_DIR/snippets.custom.yaml" ] && cp -f "$RIME_DIR/snippets.custom.yaml" "$SCRIPT_DIR/snippets.custom.yaml"
  [ -f "$RIME_DIR/custom_phrase.txt" ] && cp -f "$RIME_DIR/custom_phrase.txt" "$SCRIPT_DIR/custom_phrase.txt"

  VAULT_PASS=$(get_vault_pass || true)
  if [ -n "$VAULT_PASS" ]; then
    export RIME_VAULT_PASS="$VAULT_PASS"
    TMP_VAULT_DIR="$(mktemp -d)"
    TMP_TAR="$TMP_VAULT_DIR/rime_vault.tar.gz"
    USER_FILES=()
    for uf in "$SCRIPT_DIR"/*.user.yaml "$SCRIPT_DIR"/.rime_profile; do
      [ -f "$uf" ] && USER_FILES+=("$(basename "$uf")")
    done
    tar -czf "$TMP_TAR" -C "$SCRIPT_DIR" custom_phrase.txt snippets.custom.yaml "${USER_FILES[@]}" sync 2>/dev/null || true
    if [ -f "$TMP_TAR" ]; then
      openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:RIME_VAULT_PASS -in "$TMP_TAR" -out "$SCRIPT_DIR/vault.enc" 2>/dev/null || \
      echo "$VAULT_PASS" | openssl enc -aes-256-cbc -salt -pbkdf2 -pass stdin -in "$TMP_TAR" -out "$SCRIPT_DIR/vault.enc" 2>/dev/null || true
      echo -e "${GREEN}🔒 权威版本已加密打包 (vault.enc)！${NC}"
    fi
    rm -rf "$TMP_VAULT_DIR" 2>/dev/null || true
    unset RIME_VAULT_PASS
  fi

  cd "$SCRIPT_DIR"
  git add vault.enc custom_phrase.example.txt snippets.yaml snippets.custom.example.yaml 2>/dev/null || true
  git commit -m "restore: 强制恢复并覆盖云端私密数据 $(date '+%Y-%m-%d %H:%M:%S')" || true
  git push origin main
  if [ -f "$SCRIPT_DIR/deploy.sh" ]; then
    RIME_DIR="$RIME_DIR" QUIET=true bash "$SCRIPT_DIR/deploy.sh" || true
  fi
  notify_user "Rime 词频同步" "恢复完成" "🎉 本地权威版本已成功强制推送到云端！"
  echo -e "${GREEN}🎉 权威版本已成功覆盖并推送到云端！${NC}"
  exit 0
fi

# 1. 先拉取远程最新变更
cd "$SCRIPT_DIR"
if [ -d "$SCRIPT_DIR/.git" ]; then
  git pull --no-rebase origin main 2>/dev/null || true
fi

# 1.1 自动解密远端同步的隐私数据 (若存在密文包)
if [ -f "$SCRIPT_DIR/vault.enc" ]; then
  VAULT_PASS=$(get_vault_pass || true)
  if [ -z "$VAULT_PASS" ]; then
    echo -e "${RED}❌ 无法获取同步密码，跳过远端私密数据解密。${NC}"
  else
    export RIME_VAULT_PASS="$VAULT_PASS"
    TMP_DEC_DIR="$(mktemp -d)"
    TMP_DEC="$TMP_DEC_DIR/rime_vault_dec.tar.gz"
    TMP_UNPACK_DIR="$TMP_DEC_DIR/unpack"
    mkdir -p "$TMP_UNPACK_DIR"

    echo -e "${BLUE}🔓 正在解密远端数据包 (vault.enc)...${NC}"
    if openssl enc -d -aes-256-cbc -salt -pbkdf2 -pass env:RIME_VAULT_PASS -in "$SCRIPT_DIR/vault.enc" -out "$TMP_DEC" 2>/dev/null || \
       echo "$VAULT_PASS" | openssl enc -d -aes-256-cbc -salt -pbkdf2 -pass stdin -in "$SCRIPT_DIR/vault.enc" -out "$TMP_DEC" 2>/dev/null; then
      
      tar -xzf "$TMP_DEC" -C "$TMP_UNPACK_DIR" 2>/dev/null || true
      rm -f "$TMP_DEC"

      # 如果是 --pull-force (强制以云端覆盖本地)，跳过三路合并直接重置本地
      if [ "$PULL_FORCE" = true ]; then
        echo -e "${YELLOW}🚨 强制重置模式：正在以云端数据完全覆盖重置本地...${NC}"
        mkdir -p "$RIME_DIR/.vault_base"
        if [ -f "$TMP_UNPACK_DIR/snippets.custom.yaml" ]; then
          cp -f "$TMP_UNPACK_DIR/snippets.custom.yaml" "$SCRIPT_DIR/snippets.custom.yaml"
          cp -f "$TMP_UNPACK_DIR/snippets.custom.yaml" "$RIME_DIR/snippets.custom.yaml"
          cp -f "$TMP_UNPACK_DIR/snippets.custom.yaml" "$RIME_DIR/.vault_base/snippets.custom.base.yaml"
        fi
        if [ -f "$TMP_UNPACK_DIR/custom_phrase.txt" ]; then
          cp -f "$TMP_UNPACK_DIR/custom_phrase.txt" "$SCRIPT_DIR/custom_phrase.txt"
          cp -f "$TMP_UNPACK_DIR/custom_phrase.txt" "$RIME_DIR/custom_phrase.txt"
          cp -f "$TMP_UNPACK_DIR/custom_phrase.txt" "$RIME_DIR/.vault_base/custom_phrase.base.txt"
        fi
        if [ -d "$TMP_UNPACK_DIR/sync" ]; then
          mkdir -p "$SCRIPT_DIR/sync" "$RIME_DIR/sync"
          cp -rf "$TMP_UNPACK_DIR/sync/"* "$SCRIPT_DIR/sync/" 2>/dev/null || true
          cp -rf "$TMP_UNPACK_DIR/sync/"* "$RIME_DIR/sync/" 2>/dev/null || true
        fi
        rm -rf "$TMP_DEC_DIR" 2>/dev/null || true
        echo -e "${GREEN}🎉 本地已成功强制以云端权威版本完全重置！${NC}"
        if [ -f "$SCRIPT_DIR/deploy.sh" ]; then
          RIME_DIR="$RIME_DIR" QUIET=true bash "$SCRIPT_DIR/deploy.sh" || true
        fi
        notify_user "Rime 词频同步" "强制重置完成" "🎉 本地已完全以云端权威数据重置！"
        exit 0
      fi

      echo -e "${GREEN}✅ 远端数据包解密成功！包含内容:${NC}"
      [ -f "$TMP_UNPACK_DIR/snippets.custom.yaml" ] && echo -e "  • 个人私密片段: snippets.custom.yaml ($(wc -c < "$TMP_UNPACK_DIR/snippets.custom.yaml" | tr -d ' ') 字节)"
      [ -f "$TMP_UNPACK_DIR/custom_phrase.txt" ] && echo -e "  • 系统自定义短语: custom_phrase.txt ($(wc -l < "$TMP_UNPACK_DIR/custom_phrase.txt" | tr -d ' ') 行)"
      [ -d "$TMP_UNPACK_DIR/sync" ] && echo -e "  • 跨平台词频目录: sync/ ($(ls "$TMP_UNPACK_DIR/sync" 2>/dev/null | tr '\n' ' '))"

      # 采用 Git 3-Way Merge (三路合并模型) 增量融合 snippets.custom.yaml
      python3 -c "
import os

base_dir = '$RIME_DIR/.vault_base'
os.makedirs(base_dir, exist_ok=True)
base_file = os.path.join(base_dir, 'snippets.custom.base.yaml')
remote_file = '$TMP_UNPACK_DIR/snippets.custom.yaml'
local_file = '$RIME_DIR/snippets.custom.yaml'
if not os.path.exists(local_file) and os.path.exists('$SCRIPT_DIR/snippets.custom.yaml'):
    local_file = '$SCRIPT_DIR/snippets.custom.yaml'

def parse_snippets(fp):
    blocks = {}
    order = []
    if not os.path.exists(fp): return blocks, order
    cur_t = None
    cur_l = []
    with open(fp, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            raw = line.rstrip('\r\n')
            s = raw.strip()
            if s.startswith('/') and ':' in s:
                if cur_t and cur_l: blocks[cur_t] = cur_l
                cur_t = s.split(':')[0].strip('\"\'')
                if cur_t not in order: order.append(cur_t)
                cur_l = [raw]
            elif cur_t: cur_l.append(raw)
        if cur_t and cur_l: blocks[cur_t] = cur_l
    return blocks, order

base_b, base_o = parse_snippets(base_file)
loc_b, loc_o = parse_snippets(local_file)
rem_b, rem_o = parse_snippets(remote_file)

if not base_o and loc_o:
    base_b, base_o = loc_b, loc_o
elif not base_o and rem_o:
    base_b, base_o = rem_b, rem_o

all_triggers = []
for t in rem_o + loc_o + base_o:
    if t not in all_triggers: all_triggers.append(t)

merged_b = {}
merged_o = []
changes = []

for t in all_triggers:
    in_b = t in base_b
    in_l = t in loc_b
    in_r = t in rem_b
    b_val = '\n'.join(base_b.get(t, [])).strip()
    l_val = '\n'.join(loc_b.get(t, [])).strip()
    r_val = '\n'.join(rem_b.get(t, [])).strip()

    if in_l and not in_b and not in_r:
        merged_b[t] = loc_b[t]; merged_o.append(t); changes.append(f'+本地:{t}')
    elif in_r and not in_b and not in_l:
        merged_b[t] = rem_b[t]; merged_o.append(t); changes.append(f'+远端:{t}')
    elif in_b and not in_l and in_r:
        if r_val == b_val: changes.append(f'-本地删除:{t}')
        else: merged_b[t] = rem_b[t]; merged_o.append(t); changes.append(f'~远端更新保留:{t}')
    elif in_b and in_l and not in_r:
        if l_val == b_val: changes.append(f'-远端删除:{t}')
        else: merged_b[t] = loc_b[t]; merged_o.append(t); changes.append(f'~本地修改保留:{t}')
    elif in_l and in_r:
        if l_val == r_val:
            merged_b[t] = loc_b[t]; merged_o.append(t)
        elif l_val == b_val:
            merged_b[t] = rem_b[t]; merged_o.append(t); changes.append(f'~采用远端:{t}')
        elif r_val == b_val:
            merged_b[t] = loc_b[t]; merged_o.append(t); changes.append(f'~采用本地:{t}')
        else:
            merged_b[t] = rem_b[t]; merged_o.append(t); changes.append(f'!冲突采用远端:{t}')

header = [
    '# ==============================================================================',
    '# 🔒 个人私密代码与文本片段 (snippets.custom.yaml)',
    '# 说明：此文件包含个人敏感手机号、身份证、真实邮箱、地址等。',
    '# 受 .gitignore 保护绝不以明文提交 GitHub，由 AES-256 (vault.enc) 加密跨平台同步。',
    '# ==============================================================================',
    ''
]
res = list(header)
for t in merged_o:
    res.extend(merged_b[t])
    res.append('')
content = '\n'.join(res) + '\n'

for p in ['$SCRIPT_DIR/snippets.custom.yaml', '$RIME_DIR/snippets.custom.yaml', base_file]:
    if os.path.isdir(os.path.dirname(p)):
        with open(p, 'w', encoding='utf-8') as f: f.write(content)

summary = ', '.join(changes) if changes else '两端内容完全一致'
print(f'  🧩 [Git 3-Way Merge] 私密片段合并完成: {summary} (共 {len(merged_o)} 项)')
" 2>/dev/null || true

      # 复制同步过来的 sync 词频
      if [ -d "$TMP_UNPACK_DIR/sync" ]; then
        mkdir -p "$SCRIPT_DIR/sync" "$RIME_DIR/sync"
        cp -rf "$TMP_UNPACK_DIR/sync/"* "$SCRIPT_DIR/sync/" 2>/dev/null || true
        cp -rf "$TMP_UNPACK_DIR/sync/"* "$RIME_DIR/sync/" 2>/dev/null || true
      fi

      # 复制同步过来的个人偏好画像与外观覆盖文件 (*.user.yaml)
      if [ -f "$TMP_UNPACK_DIR/.rime_profile" ]; then
        cp -f "$TMP_UNPACK_DIR/.rime_profile" "$SCRIPT_DIR/" 2>/dev/null || true
        cp -f "$TMP_UNPACK_DIR/.rime_profile" "$RIME_DIR/" 2>/dev/null || true
      fi
      for uf in "$TMP_UNPACK_DIR"/*.user.yaml; do
        [ -f "$uf" ] || continue
        cp -f "$uf" "$SCRIPT_DIR/" 2>/dev/null || true
        cp -f "$uf" "$RIME_DIR/" 2>/dev/null || true
      done

      # 暂存远端 custom_phrase 供第 3 步增量合并
      if [ -f "$TMP_UNPACK_DIR/custom_phrase.txt" ]; then
        cp -f "$TMP_UNPACK_DIR/custom_phrase.txt" "$SCRIPT_DIR/custom_phrase.txt.remote" 2>/dev/null || true
      fi

      rm -rf "$TMP_DEC_DIR" 2>/dev/null || true
      echo -e "${GREEN}🔓 隐私短语与自造词已成功解密同步！${NC}"
    else
      rm -rf "$TMP_DEC_DIR" 2>/dev/null || true
      echo -e "${RED}❌ 严重错误：远端私密数据包 (vault.enc) 解密失败！${NC}"
      echo -e "${YELLOW}🔑 原因：当前保存的同步密码与远端不匹配（或密文损坏）。${NC}"
      echo -e "${YELLOW}🛡️ 安全保护触发：已紧急终止同步，绝不拿未解密的旧数据覆盖本地！${NC}"
      echo -e "${YELLOW}💡 解决方案：请在终端运行 ./sync.sh --reset-pass 重新输入正确密码。${NC}"
      notify_user "Rime 词频同步" "解密失败" "❌ 密码错误无法解密远端数据，请运行 ./sync.sh --reset-pass"
      exit 1
    fi
  fi
fi

# 1.2 同步最新的 Lua 扩展、代码片段与核心配置文件到当前环境
if [ -d "$SCRIPT_DIR/lua" ]; then
  mkdir -p "$RIME_DIR/lua"
  cp -rf "$SCRIPT_DIR/lua/"* "$RIME_DIR/lua/" 2>/dev/null || true
fi
if [ -f "$SCRIPT_DIR/snippets.yaml" ]; then
  cp -f "$SCRIPT_DIR/snippets.yaml" "$RIME_DIR/" 2>/dev/null || true
fi
cp -f "$SCRIPT_DIR/rime_frost.custom.yaml" "$RIME_DIR/" 2>/dev/null || true
cp -f "$SCRIPT_DIR/default.custom.yaml" "$RIME_DIR/" 2>/dev/null || true
if [ "$(uname -s)" = "Darwin" ]; then
  cp -f "$SCRIPT_DIR/squirrel.custom.yaml" "$RIME_DIR/" 2>/dev/null || true
fi

# 2. 如果是手动运行，先触发 Squirrel 导出
if [ "$IS_AUTO" = false ]; then
  echo -e "${BLUE}🔄 2. 正在触发 Rime 导出最新自造词与词频记忆...${NC}"
  if [ -f "/Library/Input Methods/Squirrel.app/Contents/MacOS/Squirrel" ]; then
    "/Library/Input Methods/Squirrel.app/Contents/MacOS/Squirrel" --sync || true
    sleep 1
  elif command -v rime_dict_manager >/dev/null 2>&1; then
    rime_dict_manager -s || true
  fi
fi

# 3. 在 macOS 上将苹果系统键盘「文本替换 (iCloud 同步)」导出为 custom_phrase.txt
APPLE_DB="$HOME/Library/KeyboardServices/TextReplacements.db"
if [ "$(uname -s)" = "Darwin" ] && [ -f "$APPLE_DB" ]; then
  echo -e "${BLUE}🍎 3. 正在读取苹果系统「文本替换 (iCloud)」作为权威词库...${NC}"
  SYNCED_COUNT=$(python3 -c "
import sqlite3, os

db_path = '$APPLE_DB'
phrase_map = {}
try:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute('SELECT ZSHORTCUT, ZPHRASE FROM ZTEXTREPLACEMENTENTRY WHERE ZWASDELETED = 0;')
    for sc, phrase in cur.fetchall():
        if sc and phrase:
            sc = sc.strip()
            phrase = phrase.strip()
            if sc and phrase:
                phrase_map[(phrase, sc)] = '1000'
except Exception:
    pass

if phrase_map:
    headers = [
        '# Rime table',
        '# coding: utf-8',
        '#@/db_name\tcustom_phrase.txt',
        '#@/db_type\ttabledb',
        '#',
        '# 苹果系统「文本替换 (iCloud)」全量同步表 (全拼 26键)',
        '# 格式：文字<Tab>编码<Tab>权重',
        '#',
        '# 此行之后不能写注释',
        ''
    ]

    lines = list(headers)
    for (phrase, sc), weight in sorted(phrase_map.items(), key=lambda x: (x[0][1], x[0][0])):
        lines.append(f'{phrase}\t{sc}\t{weight}')

    merged_content = '\n'.join(lines) + '\n'

    base_phrase = os.path.join('$RIME_DIR/.vault_base', 'custom_phrase.base.txt')
    for p in ['$SCRIPT_DIR/custom_phrase.txt', '$RIME_DIR/custom_phrase.txt', base_phrase]:
        if os.path.isdir(os.path.dirname(p)):
            with open(p, 'w', encoding='utf-8') as f:
                f.write(merged_content)

if os.path.exists('$SCRIPT_DIR/custom_phrase.txt.remote'):
    try: os.remove('$SCRIPT_DIR/custom_phrase.txt.remote')
    except: pass

print(len(phrase_map))
" 2>/dev/null || echo "0")
  if [ "$SYNCED_COUNT" -gt 0 ] 2>/dev/null; then
    echo -e "${GREEN}✅ 成功同步 $SYNCED_COUNT 条系统短语（与 iCloud 完全对齐，置顶第 1 位）！${NC}"
    if [ -f "$SCRIPT_DIR/deploy.sh" ]; then
      RIME_DIR="$RIME_DIR" QUIET=true bash "$SCRIPT_DIR/deploy.sh" || true
    fi
  fi
elif [ -f "$SCRIPT_DIR/custom_phrase.txt.remote" ]; then
  # 非 macOS 或未读取到 iCloud 数据库时，应用从远端密文包解密出来的权威版本
  cp -f "$SCRIPT_DIR/custom_phrase.txt.remote" "$SCRIPT_DIR/custom_phrase.txt" 2>/dev/null || true
  cp -f "$SCRIPT_DIR/custom_phrase.txt.remote" "$RIME_DIR/custom_phrase.txt" 2>/dev/null || true
  rm -f "$SCRIPT_DIR/custom_phrase.txt.remote" 2>/dev/null || true
  echo -e "${GREEN}✅ 已应用解密出的权威 custom_phrase.txt 短语库！${NC}"
fi

# 4. 归档词频文件并进行 AES-256 密文打包 (保护隐私短语与个人打字记录)
echo -e "${BLUE}📦 4. 正在归档词频并进行 AES-256 加密打包...${NC}"

# 4.0 确保用户目录中的私密片段同步回仓库目录 (以最新修改时间为准，跨平台兼容)
get_file_mtime() {
  local f="$1"
  [ -f "$f" ] || { echo 0; return; }
  if [ "$(uname -s)" = "Darwin" ]; then
    stat -f %m "$f" 2>/dev/null || echo 0
  else
    stat -c %Y "$f" 2>/dev/null || echo 0
  fi
}

if [ -f "$RIME_DIR/snippets.custom.yaml" ] && [ -f "$SCRIPT_DIR/snippets.custom.yaml" ]; then
  rime_mtime=$(get_file_mtime "$RIME_DIR/snippets.custom.yaml")
  repo_mtime=$(get_file_mtime "$SCRIPT_DIR/snippets.custom.yaml")
  if [ "$rime_mtime" -gt "$repo_mtime" ]; then
    cp -f "$RIME_DIR/snippets.custom.yaml" "$SCRIPT_DIR/snippets.custom.yaml"
  fi
elif [ -f "$RIME_DIR/snippets.custom.yaml" ]; then
  cp -f "$RIME_DIR/snippets.custom.yaml" "$SCRIPT_DIR/snippets.custom.yaml"
fi

# 4.5 合并完成后立即重新部署：让从云端 3-way merge 进来的私密片段/短语在当前进程内生效
# （Squirrel --reload 会 finalize+initialize librime，Lua 与 yaml 一并重载；Weasel 侧常驻需另行重启）
if [ -f "$SCRIPT_DIR/deploy.sh" ]; then
  RIME_DIR="$RIME_DIR" QUIET=true bash "$SCRIPT_DIR/deploy.sh" || true
fi

mkdir -p "$SCRIPT_DIR/sync"
if [ -d "$RIME_DIR/sync" ]; then
  cp -rf "$RIME_DIR/sync/"* "$SCRIPT_DIR/sync/" 2>/dev/null || true
  find "$SCRIPT_DIR/sync" -type f ! -name "*.userdb.txt" -delete 2>/dev/null || true
fi

# 将 custom_phrase.txt、snippets.custom.yaml 与 sync/ 打包加密为 vault.enc
VAULT_PASS=$(get_vault_pass || true)
if [ -n "$VAULT_PASS" ]; then
  export RIME_VAULT_PASS="$VAULT_PASS"
  TMP_VAULT_DIR="$(mktemp -d)"
  TMP_TAR="$TMP_VAULT_DIR/rime_vault.tar.gz"
  USER_FILES=()
  for uf in "$SCRIPT_DIR"/*.user.yaml "$SCRIPT_DIR"/.rime_profile; do
    [ -f "$uf" ] && USER_FILES+=("$(basename "$uf")")
  done
  tar -czf "$TMP_TAR" -C "$SCRIPT_DIR" custom_phrase.txt snippets.custom.yaml "${USER_FILES[@]}" sync 2>/dev/null || true
  if [ -f "$TMP_TAR" ]; then
    openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:RIME_VAULT_PASS -in "$TMP_TAR" -out "$SCRIPT_DIR/vault.enc" 2>/dev/null || \
    echo "$VAULT_PASS" | openssl enc -aes-256-cbc -salt -pbkdf2 -pass stdin -in "$TMP_TAR" -out "$SCRIPT_DIR/vault.enc" 2>/dev/null || true
    echo -e "${GREEN}🔒 隐私短语、私有片段与自造词已成功通过 AES-256 加密保护 (vault.enc)！${NC}"
  fi
  rm -rf "$TMP_VAULT_DIR" 2>/dev/null || true
  unset RIME_VAULT_PASS
fi

# 5. 提交并推送到 GitHub (明文短语、私有片段与词频由 .gitignore 拦截，仅推送密文)
echo -e "${BLUE}🚀 5. 正在推送到远程 GitHub 仓库...${NC}"
cd "$SCRIPT_DIR"
git add vault.enc custom_phrase.example.txt snippets.yaml snippets.custom.example.yaml 2>/dev/null || true

if git diff-index --quiet HEAD --; then
  echo -e "${GREEN}✨ 词频与短语已是最新，无新增改动。${NC}"
  notify_user "Rime 词频同步" "已是最新" "✨ 自造词与短语均已保持最新状态！"
else
  git commit -m "sync: 自动同步加密词频与文本替换短语 $(date '+%Y-%m-%d %H:%M:%S')"
  
  PUSH_SUCCESS=false
  for i in {1..3}; do
    if git push origin main; then
      PUSH_SUCCESS=true
      break
    else
      echo "推送重试 ($i/3)..."
      git pull --rebase origin main 2>/dev/null || true
      sleep 2
    fi
  done

  if [ "$PUSH_SUCCESS" = true ]; then
    echo -e "${GREEN}🎉 密文词频包已成功推送到远程仓库！${NC}"
    notify_user "Rime 词频同步" "同步成功" "🎉 词频与私有短语已安全加密备份到 GitHub！"
  else
    echo "⚠️ 推送失败，请检查网络连接。"
    notify_user "Rime 词频同步" "推送失败" "⚠️ 词频加密包推送失败，请检查网络连接。"
  fi
fi

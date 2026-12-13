#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
# Rime 核心配置动态组装与渲染引擎 (rime_generator.py)
# 职责：
#   1. 根据用户画像 (.rime_profile) 动态渲染词库聚合表 (rime_frost.extended.dict.yaml)
#   2. 动态生成目标方案补丁 (<schema>.custom.yaml)，精准区分 rime-frost 全拼/双拼、
#      rime_frost_wubi86 五笔与 rime-ice / custom 框架
#   3. 安全融合用户个性化覆盖文件 (*.user.yaml)，合并 app_options / style 等嵌套区块，
#      杜绝 patch: 下出现重复顶层键或 style: vs style/* 冲突
#   4. 动态生成 default.custom.yaml 指向当前活跃主方案
#
# 注意：本模块作为纯渲染库与 CLI 使用，绝不默认篡改 Git 仓库根目录的受控文件，
#       必须通过 --out-dir 显式指定输出目录。
# ==============================================================================

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Dict, List, Optional, Tuple


DEFAULT_PROFILE: Dict[str, str] = {
    'RIME_FRAMEWORK': 'rime-frost',
    'RIME_CUSTOM_REPO': '',
    'RIME_SCHEMA': 'rime_frost',
    'RIME_MODEL': 'wanxiang_lts',
    'RIME_CUSTOM_MODEL_URL': '',
    'RIME_ENABLE_MOE': 'true',
    'RIME_ENABLE_CELLS': 'true',
    'RIME_ENABLE_TENCENT': 'false',
    'RIME_CUSTOM_DICT_URL': '',
}


def load_profile(profile_path: Optional[str]) -> Dict[str, str]:
    profile = dict(DEFAULT_PROFILE)
    if profile_path and os.path.exists(profile_path):
        try:
            with open(profile_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and '=' in line:
                        k, v = line.split('=', 1)
                        k = k.strip()
                        v = v.strip().strip('"\'')
                        profile[k] = v
        except Exception as e:
            print(f"⚠️ 读取画像配置失败: {e}", file=sys.stderr)
    return profile


def _is_frost_pinyin(profile: Dict[str, str], schema_id: str) -> bool:
    framework = (profile.get('RIME_FRAMEWORK') or 'rime-frost').strip().lower()
    if framework != 'rime-frost':
        return False
    return schema_id == 'rime_frost' or schema_id.startswith('rime_frost_double_pinyin')


def _is_frost_wubi(profile: Dict[str, str], schema_id: str) -> bool:
    framework = (profile.get('RIME_FRAMEWORK') or 'rime-frost').strip().lower()
    if framework != 'rime-frost':
        return False
    return schema_id == 'rime_frost_wubi86' or 'wubi' in schema_id.lower()


def render_extended_dict(profile: Dict[str, str], out_path: str) -> None:
    enable_moe = profile.get('RIME_ENABLE_MOE', 'true').strip().lower() == 'true'
    enable_cells = profile.get('RIME_ENABLE_CELLS', 'true').strip().lower() == 'true'
    enable_tencent = profile.get('RIME_ENABLE_TENCENT', 'false').strip().lower() == 'true'

    tables = [
        'cn_dicts/8105',
        'cn_dicts/41448',
        'cn_dicts/GB18030-2022',
        'cn_dicts/base',
        'cn_dicts/ext',
        'cn_dicts/others',
        'cn_dicts/corrections',
    ]
    if enable_tencent:
        tables.append('cn_dicts/tencent')
    if enable_cells:
        tables.extend([
            'cn_dicts_cell/medication',
            'cn_dicts_cell/industry_product',
            'cn_dicts_cell/exthot',
            'cn_dicts_cell/chess',
            'cn_dicts_cell/chess2',
            'cn_dicts_cell/animal',
            'cn_dicts_cell/game',
            'cn_dicts_cell/idiom',
            'cn_dicts_cell/sport',
            'cn_dicts_cell/media',
            'cn_dicts_cell/shulihua',
            'cn_dicts_cell/food',
            'cn_dicts_cell/inputmethod',
            'cn_dicts_cell/history',
            'cn_dicts_cell/place',
            'cn_dicts_cell/geography',
            'cn_dicts_cell/name2',
            'cn_dicts_cell/literature',
            'cn_dicts_cell/music',
            'cn_dicts_cell/computer',
            'cn_dicts_cell/composite',
            'cn_dicts_cell/luna',
            'cn_dicts_cell/name',
        ])
    if enable_moe:
        tables.append('moe')

    content = [
        '# Rime Extended Dictionary',
        '# 动态生成：根据 .rime_profile 自选词库精准挂载（杜绝缺失依赖引发编译崩溃）',
        '',
        '---',
        'name: rime_frost.extended',
        'version: "2026.11.05"',
        'sort: by_weight',
        'use_preset_vocabulary: false',
        'import_tables:',
    ]
    for t in tables:
        content.append(f'  - {t}')
    content.append('...\n')

    text = '\n'.join(content)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(text)


def render_schema_custom(profile: Dict[str, str], schema_id: str, out_path: str) -> None:
    model_choice = profile.get('RIME_MODEL', 'wanxiang_lts').strip().lower()
    enable_wanxiang = model_choice == 'wanxiang_lts'

    frost_pinyin = _is_frost_pinyin(profile, schema_id)
    frost_wubi = _is_frost_wubi(profile, schema_id)

    sections: List[str] = [
        f"""# ==============================================================================
# Rime 方案补丁: {schema_id}.custom.yaml
# 动态生成：按框架与方案类型精准注入 Snippets、UUID、盘古空格与可选万象模型
# ==============================================================================
patch:
  # 初始状态设为英文 (reset: 1，全局默认英文，仅少数浏览器/聊天软件自动切中文)
  "switches/@0/reset": 1""",
    ]

    if frost_pinyin:
        sections.append("""  # 默认开启 Emoji 候选项直接输出 (💀 关 / 😄 开)
  "switches/@4/reset": 1""")

    sections.append("""  # 彻底关闭候选词后的拼音注释与多余提示
  "translator/always_show_comments": false
  "translator/spelling_hints": 0""")

    if frost_pinyin:
        sections.append("""  # 挂载聚合词库 (包含细胞词库与可选 MoeType)
  "translator/dictionary": rime_frost.extended""")

    sections.append("""  # 自定义短语 (系统文本替换)：设置超高权重确保永远排在首选第 1 位
  "custom_phrase/initial_quality": 999
  "custom_phrase/enable_sentence": false""")

    if enable_wanxiang and not frost_wubi:
        sections.append("""  # 挂载万象 (Wanxiang) LTS 语言模型提升长句整句命中率
  "grammar/language": wanxiang-lts-zh-hans
  "grammar/collocation_max_length": 5
  "grammar/collocation_min_length": 2
  "grammar/non_collocation_penalty": -4
  "translator/grammar_penalty": -4""")

    sections.append("""  # 符号系统：导入正统 symbols_v.yaml
  "punctuator/symbols":
    __include: symbols_v:/symbols

  # 标点符号定制：中文模式下单双引号直接输出标准英文半角直引号 ' 与 "
  "punctuator/half_shape/'": "'"
  'punctuator/half_shape/"': '"'

  # 正则识别器：
  # 1. 严格限制计算器仅由大写 C+数字 引导 (如 C1+1)
  # 2. 释放 v 给 symbols 符号系统 (如 vfh 符号, vjt 箭头, vsz 数字)
  # 3. 赋予 / 给 Snippets 代码片段引擎 (支持短横线 -，如 /sh, /git, /todo-1)
  "recognizer/patterns/calculator": "^C[0-9].*$"
  "recognizer/patterns/punct": "^v([0-9]|10|[A-Za-z]+)$"
  "recognizer/patterns/snippets": "^/([a-zA-Z0-9_-]+)?$"

  # 快捷键：分号 ; 快捷选第 2 项，减号 - 向上翻页，等号 = 向下翻页
  "key_binder/bindings":
    - { when: has_menu, accept: semicolon, send: 2 }
    - { when: has_menu, accept: minus, send: Page_Up }
    - { when: has_menu, accept: equal, send: Page_Down }

  # 扩展翻译器：追加 UUID 随机生成与 Snippets 片段展开功能（不依赖上游翻译器数量）
  "engine/translators/@after last": lua_translator@*uuid
  "engine/translators/@next": lua_translator@*snippets""")

    if frost_pinyin:
        sections.append("""  # 优化滤镜列表：加入盘古之白中英微距排版滤镜
  "engine/filters":
    - reverse_lookup_filter@radical_reverse_lookup
    - lua_filter@*autocap_filter
    - lua_filter@*v_filter
    - lua_filter@*pin_cand_filter
    - lua_filter@*reduce_english_filter
    - lua_filter@*aux_lookup_filter
    - lua_filter@*cn_en_spacer
    - simplifier@emoji
    - simplifier@chaifen
    - simplifier@chaifen_all
    - simplifier@chinese_english
    - simplifier@traditionalize
    - simplifier@mars
    - uniquifier""")
    else:
        sections.append("""  # 安全注入盘古之白中英微距排版滤镜（保留原方案滤镜链，不覆盖五笔/雾凇/自定义滤镜）
  "engine/filters/@before last": lua_filter@*cn_en_spacer""")

    if not frost_wubi:
        sections.append("""  # 英文词典权重 (退格时不丢词)
  "melt_eng/initial_quality": 2""")

    sections.append("""  # 空码（无候选词）时永不自动清空：刻意不设置 speller/auto_clear，
  # 保持引擎默认 kClearNone。（若设为 manual，引擎会在按下下一个键前、
  # 缓冲区仍无候选时清空整个输入码，导致输入英文如 ikura 到一半时前面部分消失。）""")

    content = '\n\n'.join(sections) + '\n'
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(content)


def render_default_custom(schema_id: str, out_path: str) -> None:
    content = f"""# ==============================================================================
# Rime 全局默认配置补丁: default.custom.yaml
# 动态生成：锁定当前用户自选的主输入方案为 {schema_id}
# ==============================================================================
patch:
  # 输入方案列表：仅保留当前用户自选方案
  schema_list:
    - schema: {schema_id}

  # 候选词数量
  menu/page_size: 5

  # 分应用中西文切换隔离保护 (将 ascii_mode 移出 save_options)
  switcher/save_options:
    - full_shape
    - ascii_punct
    - traditionalization
    - emoji
    - chinese_english
    - chaifen
    - mars
    - pin_cand

  # 中文模式下单双引号直接输出标准英文半角直引号 ' 与 "
  "punctuator/half_shape/'": "'"
  'punctuator/half_shape/"': '"'

  # 中西文切换快捷键
  ascii_composer:
    good_old_caps_lock: true
    switch_key:
      Caps_Lock: clear
      Shift_L: inline_ascii
      Shift_R: clear
      Control_L: noop
      Control_R: noop
"""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(content)


# ------------------------------------------------------------------------------
# 纯标准库 YAML patch 安全融合逻辑（零第三方依赖，保留 base 注释与排版）
# ------------------------------------------------------------------------------

def _line_indent(line: str) -> int:
    expanded = line.expandtabs(2)
    return len(expanded) - len(expanded.lstrip(' '))


def _is_blank_or_comment(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith('#')


def _parse_yaml_kv(line: str) -> Optional[Tuple[str, str, str]]:
    """解析单行 YAML mapping 键值，返回 (raw_key, norm_key, value_str)。

    支持带引号的键（如 "style/font_face": ...、"code - insiders.exe": # 注释）与
    不带引号的键（如 style/color_scheme: aqua、app_options: # 注释）。
    若该行不是 mapping 键值（如注释、空行、列表项），返回 None。
    """
    s = line.strip()
    if not s or s.startswith('#') or s.startswith('- '):
        return None

    if s[0] in ('"', "'"):
        quote = s[0]
        i = 1
        while i < len(s):
            if s[i] == '\\' and quote == '"' and i + 1 < len(s):
                i += 2
                continue
            if s[i] == quote:
                break
            i += 1
        if i >= len(s):
            return None
        raw_key = s[: i + 1]
        norm_key = s[1:i]
        after = s[i + 1 :].lstrip()
        if not after.startswith(':'):
            return None
        rest = after[1:].strip()
        value = '' if rest.startswith('#') else rest
        return (raw_key, norm_key, value)

    m = re.match(r'^([^:#][^:]*?):(?:\s+(.*)|\s*)$', s)
    if not m:
        return None
    raw_key = m.group(1).strip()
    norm_key = raw_key
    rest = (m.group(2) or '').strip()
    value = '' if rest.startswith('#') else rest
    return (raw_key, norm_key, value)


def _normalize_child_lines(child_lines: List[str], target_indent: int) -> List[str]:
    """将一组子块行按相对缩进平移到 target_indent，保留内部层次。"""
    non_empty = [ln for ln in child_lines if ln.strip()]
    if not non_empty:
        return []
    min_indent = min(_line_indent(ln) for ln in non_empty)
    out: List[str] = []
    for ln in child_lines:
        if not ln.strip():
            continue
        rel = max(0, _line_indent(ln) - min_indent)
        out.append((' ' * (target_indent + rel)) + ln.strip() + '\n')
    return out


def _parse_user_patch(
    user_lines: List[str],
) -> Tuple[
    Dict[str, Tuple[str, List[str]]],
    Dict[str, Tuple[str, str, List[str]]],
    List[Tuple[str, str, str, List[str]]],
]:
    """解析 *.user.yaml 中的 patch: 条目。

    返回:
      - user_app_options: {norm_app_key: (raw_app_key, child_lines)}
      - user_style_updates: {subkey: (raw_subkey, value, child_lines)}
      - user_other_entries: [(norm_key, raw_key, value, child_lines)]
    """
    in_patch = False
    active_lines: List[str] = []
    for line in user_lines:
        if not in_patch:
            if re.match(r'^patch:\s*(?:#.*)?$', line.strip()):
                in_patch = True
            continue
        if _is_blank_or_comment(line):
            continue
        if _line_indent(line) == 0:
            break
        active_lines.append(line.rstrip('\r\n'))

    user_app_options: Dict[str, Tuple[str, List[str]]] = {}
    user_style_updates: Dict[str, Tuple[str, str, List[str]]] = {}
    user_other_entries: List[Tuple[str, str, str, List[str]]] = []

    if not active_lines:
        return user_app_options, user_style_updates, user_other_entries

    entry_indent = min(_line_indent(ln) for ln in active_lines)
    grouped: List[Tuple[str, str, str, List[str]]] = []
    current: Optional[Tuple[str, str, str, List[str]]] = None

    for ln in active_lines:
        ind = _line_indent(ln)
        if ind == entry_indent:
            kv = _parse_yaml_kv(ln)
            if kv is None:
                continue
            raw_key, norm_key, value = kv
            current = (raw_key, norm_key, value, [])
            grouped.append(current)
        elif current is not None and ind > entry_indent:
            current[3].append(ln)

    for raw_key, norm_key, value, child_lines in grouped:
        if norm_key == 'app_options' and value == '':
            if child_lines:
                app_indent = min(_line_indent(ln) for ln in child_lines)
                cur_app: Optional[str] = None
                for cln in child_lines:
                    cind = _line_indent(cln)
                    if cind == app_indent:
                        ckv = _parse_yaml_kv(cln)
                        if ckv is None:
                            cur_app = None
                            continue
                        a_raw, a_norm, a_val = ckv
                        cur_app = a_norm
                        user_app_options[a_norm] = (a_raw, [cln] if a_val else [])
                        if a_val:
                            # 单行形式如 app: { ascii_mode: true }
                            user_app_options[a_norm] = (a_raw, [f'__INLINE__:{a_val}'])
                    elif cur_app is not None and cind > app_indent:
                        user_app_options[cur_app][1].append(cln)
        elif norm_key == 'style' and value == '':
            if child_lines:
                style_indent = min(_line_indent(ln) for ln in child_lines)
                cur_sk: Optional[str] = None
                for cln in child_lines:
                    cind = _line_indent(cln)
                    if cind == style_indent:
                        ckv = _parse_yaml_kv(cln)
                        if ckv is None:
                            cur_sk = None
                            continue
                        s_raw, s_norm, s_val = ckv
                        cur_sk = s_norm
                        user_style_updates[s_norm] = (s_raw, s_val, [])
                    elif cur_sk is not None and cind > style_indent:
                        user_style_updates[cur_sk][2].append(cln)
        elif norm_key.startswith('style/') and len(norm_key) > len('style/'):
            subkey = norm_key[len('style/') :]
            user_style_updates[subkey] = (subkey, value, child_lines)
        else:
            user_other_entries.append((norm_key, raw_key, value, child_lines))

    return user_app_options, user_style_updates, user_other_entries


def _find_patch_bounds(lines: List[str]) -> Tuple[Optional[int], int, int]:
    """返回 (patch_idx, patch_end, patch_child_indent)。"""
    patch_idx: Optional[int] = None
    for i, ln in enumerate(lines):
        if re.match(r'^patch:\s*(?:#.*)?$', ln.strip()):
            patch_idx = i
            break
    if patch_idx is None:
        return None, len(lines), 2

    patch_child_indent: Optional[int] = None
    patch_end = len(lines)
    for i in range(patch_idx + 1, len(lines)):
        if _is_blank_or_comment(lines[i]):
            continue
        ind = _line_indent(lines[i])
        if ind == 0:
            patch_end = i
            break
        if patch_child_indent is None:
            patch_child_indent = ind

    # 回退尾部的空行，保持追加时整洁
    content_end = patch_end
    while content_end > patch_idx + 1 and lines[content_end - 1].strip() == '':
        content_end -= 1

    return patch_idx, content_end, (patch_child_indent if patch_child_indent is not None else 2)


def _find_entry_span(
    lines: List[str],
    start_idx: int,
    end_idx: int,
    entry_indent: int,
    target_norm_key: str,
) -> Optional[Tuple[int, int, int, str]]:
    """在 lines[start_idx:end_idx] 中查找缩进为 entry_indent、归一化键名为 target_norm_key 的条目。

    返回 (entry_start, content_end, raw_end, raw_key)，其中 content_end 已剥离尾部空行与
    属于下一同级条目的前置注释。
    """
    i = start_idx
    while i < end_idx:
        ln = lines[i]
        if _is_blank_or_comment(ln):
            i += 1
            continue
        ind = _line_indent(ln)
        if ind < entry_indent:
            break
        if ind == entry_indent:
            kv = _parse_yaml_kv(ln)
            if kv is not None and kv[1] == target_norm_key:
                raw_key = kv[0]
                j = i + 1
                while j < end_idx:
                    if not _is_blank_or_comment(lines[j]) and _line_indent(lines[j]) <= entry_indent:
                        break
                    j += 1
                raw_end = j
                content_end = raw_end
                while content_end > i + 1:
                    prev = lines[content_end - 1]
                    if prev.strip() == '':
                        content_end -= 1
                    elif prev.lstrip().startswith('#') and _line_indent(prev) <= entry_indent:
                        content_end -= 1
                    else:
                        break
                return (i, content_end, raw_end, raw_key)
        i += 1
    return None


def _detect_child_indent(lines: List[str], blk_start: int, blk_content_end: int, fallback: int) -> int:
    for i in range(blk_start + 1, blk_content_end):
        if not _is_blank_or_comment(lines[i]):
            return _line_indent(lines[i])
    return fallback


def merge_user_yaml(base_path: str, user_path: str, out_path: str) -> None:
    if not os.path.exists(base_path):
        return

    with open(base_path, 'r', encoding='utf-8') as f:
        base_lines = f.readlines()

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    if not user_path or not os.path.exists(user_path):
        if os.path.abspath(base_path) != os.path.abspath(out_path):
            with open(out_path, 'w', encoding='utf-8') as f:
                f.writelines(base_lines)
        return

    with open(user_path, 'r', encoding='utf-8') as f:
        user_lines = f.readlines()

    user_app_options, user_style_updates, user_other_entries = _parse_user_patch(user_lines)

    # 若 user 文件无任何生效配置项（例如全是注释），直接原样输出 base
    if not user_app_options and not user_style_updates and not user_other_entries:
        with open(out_path, 'w', encoding='utf-8') as f:
            f.writelines(base_lines)
        return

    lines = list(base_lines)
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'

    patch_idx, _, patch_child_indent = _find_patch_bounds(lines)
    if patch_idx is None:
        lines.append('\npatch:\n')
        patch_idx = len(lines) - 1
        patch_child_indent = 2

    to_append_blocks: List[List[str]] = []

    # 1. 安全合并 app_options:
    if user_app_options:
        p_idx, p_end, p_ind = _find_patch_bounds(lines)
        assert p_idx is not None
        app_span = _find_entry_span(lines, p_idx + 1, p_end, p_ind, 'app_options')
        if app_span is not None:
            blk_start, blk_end, _, _ = app_span
            child_ind = _detect_child_indent(lines, blk_start, blk_end, p_ind + 2)
            for norm_app, (raw_app, prop_lines) in user_app_options.items():
                p_idx, p_end, p_ind = _find_patch_bounds(lines)
                assert p_idx is not None
                app_span = _find_entry_span(lines, p_idx + 1, p_end, p_ind, 'app_options')
                assert app_span is not None
                blk_start, blk_end, _, _ = app_span

                if len(prop_lines) == 1 and prop_lines[0].startswith('__INLINE__:'):
                    inline_val = prop_lines[0][len('__INLINE__:') :]
                    new_entry = [f"{' ' * child_ind}{raw_app}: {inline_val}\n"]
                else:
                    new_entry = [f"{' ' * child_ind}{raw_app}:\n"] + _normalize_child_lines(
                        prop_lines, child_ind + 2
                    )

                existing_app = _find_entry_span(lines, blk_start + 1, blk_end, child_ind, norm_app)
                if existing_app is not None:
                    c_start, c_end, _, _ = existing_app
                    lines[c_start:c_end] = new_entry
                else:
                    lines[blk_end:blk_end] = new_entry
        else:
            block = [f"{' ' * p_ind}app_options:\n"]
            child_ind = p_ind + 2
            for _, (raw_app, prop_lines) in user_app_options.items():
                if len(prop_lines) == 1 and prop_lines[0].startswith('__INLINE__:'):
                    inline_val = prop_lines[0][len('__INLINE__:') :]
                    block.append(f"{' ' * child_ind}{raw_app}: {inline_val}\n")
                else:
                    block.append(f"{' ' * child_ind}{raw_app}:\n")
                    block.extend(_normalize_child_lines(prop_lines, child_ind + 2))
            to_append_blocks.append(block)

    # 2. 安全合并 style: 与 style/<key>:
    if user_style_updates:
        p_idx, p_end, p_ind = _find_patch_bounds(lines)
        assert p_idx is not None
        style_span = _find_entry_span(lines, p_idx + 1, p_end, p_ind, 'style')
        if style_span is not None:
            blk_start, blk_end, _, _ = style_span
            child_ind = _detect_child_indent(lines, blk_start, blk_end, p_ind + 2)
            for subkey, (raw_subkey, subval, sub_children) in user_style_updates.items():
                p_idx, p_end, p_ind = _find_patch_bounds(lines)
                assert p_idx is not None
                style_span = _find_entry_span(lines, p_idx + 1, p_end, p_ind, 'style')
                assert style_span is not None
                blk_start, blk_end, _, _ = style_span

                if sub_children:
                    new_entry = [f"{' ' * child_ind}{raw_subkey}:\n"] + _normalize_child_lines(
                        sub_children, child_ind + 2
                    )
                else:
                    new_entry = [f"{' ' * child_ind}{raw_subkey}: {subval}\n"]

                existing_style_key = _find_entry_span(lines, blk_start + 1, blk_end, child_ind, subkey)
                if existing_style_key is not None:
                    c_start, c_end, _, _ = existing_style_key
                    lines[c_start:c_end] = new_entry
                else:
                    lines[blk_end:blk_end] = new_entry
        else:
            # base 使用扁平 "style/<key>"（例如 weasel.custom.yaml），避免混入嵌套 style: 产生冲突
            for subkey, (_, subval, sub_children) in user_style_updates.items():
                p_idx, p_end, p_ind = _find_patch_bounds(lines)
                assert p_idx is not None
                flat_norm = f'style/{subkey}'
                existing_flat = _find_entry_span(lines, p_idx + 1, p_end, p_ind, flat_norm)
                if existing_flat is not None:
                    e_start, e_end, _, existing_raw_key = existing_flat
                    if sub_children:
                        new_entry = [f"{' ' * p_ind}{existing_raw_key}:\n"] + _normalize_child_lines(
                            sub_children, p_ind + 2
                        )
                    else:
                        new_entry = [f"{' ' * p_ind}{existing_raw_key}: {subval}\n"]
                    lines[e_start:e_end] = new_entry
                else:
                    if sub_children:
                        block = [f'{" " * p_ind}"{flat_norm}":\n'] + _normalize_child_lines(
                            sub_children, p_ind + 2
                        )
                    else:
                        block = [f'{" " * p_ind}"{flat_norm}": {subval}\n']
                    to_append_blocks.append(block)

    # 3. 安全合并其他顶层 patch 键（如 preset_color_schemes/... 等）
    for norm_key, raw_key, value, child_lines in user_other_entries:
        p_idx, p_end, p_ind = _find_patch_bounds(lines)
        assert p_idx is not None
        if child_lines:
            header = f"{' ' * p_ind}{raw_key}:\n" if not value else f"{' ' * p_ind}{raw_key}: {value}\n"
            new_entry = [header] + _normalize_child_lines(child_lines, p_ind + 2)
        else:
            new_entry = [f"{' ' * p_ind}{raw_key}: {value}\n"]

        existing_other = _find_entry_span(lines, p_idx + 1, p_end, p_ind, norm_key)
        if existing_other is not None:
            e_start, e_end, _, _ = existing_other
            lines[e_start:e_end] = new_entry
        else:
            to_append_blocks.append(new_entry)

    # 4. 追加未在 base 中出现的新顶层条目
    if to_append_blocks:
        p_idx, p_end, p_ind = _find_patch_bounds(lines)
        assert p_idx is not None
        append_lines: List[str] = ['\n', f"{' ' * p_ind}# ─── 个人用户覆盖 (from *.user.yaml) ───\n"]
        for blk in to_append_blocks:
            append_lines.extend(blk)
        lines[p_end:p_end] = append_lines

    with open(out_path, 'w', encoding='utf-8') as f:
        f.writelines(lines)


def generate_all(profile: Dict[str, str], out_dir: str) -> List[str]:
    """根据用户画像将所有动态配置渲染到 out_dir，返回生成的文件路径列表。"""
    os.makedirs(out_dir, exist_ok=True)
    schema_id = (profile.get('RIME_SCHEMA') or 'rime_frost').strip()
    generated: List[str] = []

    if _is_frost_pinyin(profile, schema_id):
        ext_dict_path = os.path.join(out_dir, 'rime_frost.extended.dict.yaml')
        render_extended_dict(profile, ext_dict_path)
        generated.append(ext_dict_path)

    schema_custom_path = os.path.join(out_dir, f'{schema_id}.custom.yaml')
    render_schema_custom(profile, schema_id, schema_custom_path)
    generated.append(schema_custom_path)

    default_custom_path = os.path.join(out_dir, 'default.custom.yaml')
    render_default_custom(schema_id, default_custom_path)
    generated.append(default_custom_path)

    return generated


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default_profile = os.path.join(repo_root, '.rime_profile')

    parser = argparse.ArgumentParser(
        description='Rime 核心配置动态渲染引擎（纯渲染模式，必须显式指定 --out-dir）'
    )
    parser.add_argument(
        '--profile',
        default=default_profile,
        help='用户画像文件路径 (默认: <repo>/.rime_profile)',
    )
    parser.add_argument(
        '--out-dir',
        required=True,
        help='渲染输出目录（必填，防止无意篡改 Git 仓库根目录受控文件）',
    )
    args = parser.parse_args(argv)

    profile = load_profile(args.profile)
    generated = generate_all(profile, args.out_dir)
    for path in generated:
        print(f"✅ 已渲染: {path}")
    return 0


if __name__ == '__main__':
    sys.exit(main())

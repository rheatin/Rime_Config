-- ==============================================================================
-- 盘古之白 (Pangu Spacer) - 中文与英数之间自动优雅插入半角空格
-- 示例：`使用iPhone16打字` → `使用 iPhone16 打字`
-- ==============================================================================

-- 精确匹配 UTF-8 BMP 中日韩统一表意文字 (U+4E00..U+9FFF)：
--   U+4E00..U+4FFF -> 0xE4 0xB8..0xBF 0x80..0xBF (\228[\184-\191][\128-\191])
--   U+5000..U+9FFF -> 0xE5..0xE9 0x80..0xBF 0x80..0xBF ([\229-\233][\128-\191][\128-\191])
local CJK_PATTERNS = {
    "\228[\184-\191][\128-\191]",
    "[\229-\233][\128-\191][\128-\191]",
}

-- 跳过结构化 / 字面量候选项，避免破坏 /snippets、日期（如 2026年12月6日）、UUID、标点与 URL
-- 注：date_translator.lua 产出的 Candidate type 为空字符串 ""，而正常词典/拼音候选为 phrase/sentence/table/completion/simplified 等
local SKIP_TYPES = {
    [""] = true,         -- lua/date_translator.lua 等未标注 type 的结构化翻译器
    snippet = true,      -- lua/snippets.lua
    date = true,
    time = true,
    datetime = true,
    timestamp = true,
    week = true,
    uuid = true,         -- lua/uuid.lua
    punct = true,
    raw = true,
    url = true,
}

local function add_pangu_spaces(s)
    for _, pat in ipairs(CJK_PATTERNS) do
        -- 在中文字符后与英文字母/数字前插入空格
        s = s:gsub("(" .. pat .. ")([%a%d])", "%1 %2")
        -- 在英文字母/数字后与中文字符前插入空格
        s = s:gsub("([%a%d])(" .. pat .. ")", "%1 %2")
    end
    return s
end

-- 判断文本是否同时包含中文字符与英文字母/数字
local function is_mixed_cn_en_num(s)
    if not s:find("[%a%d]") then
        return false
    end
    for _, pat in ipairs(CJK_PATTERNS) do
        if s:find(pat) then
            return true
        end
    end
    return false
end

local function cn_en_spacer(input, env)
    for cand in input:iter() do
        local c = cand
        if not SKIP_TYPES[c.type or ""] and is_mixed_cn_en_num(c.text) then
            local spaced_text = add_pangu_spaces(c.text)
            if spaced_text ~= c.text then
                c = c:to_shadow_candidate(c.type, spaced_text, c.comment)
            end
        end
        yield(c)
    end
end

return cn_en_spacer

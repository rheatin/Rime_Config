local function yield_cand(seg, text)
	local cand = Candidate("uuid", seg.start, seg._end, text, "")
	cand.quality = 100
	yield(cand)
end

local fmt = string.format
local rand = math.random
local randomseed = math.randomseed

local function generate_uuid_v4()
	return fmt(
		"%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		((rand(0, 255) % 16) + 64),
		rand(0, 255),
		((rand(0, 255) % 64) + 128),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255),
		rand(0, 255)
	)
end

local M = {}

function M.init(env)
	randomseed(math.floor(os.time() + os.clock() * 1000))
	local ns = (env.name_space or "uuid"):gsub("^%*", "")
	env.uuid_trigger = env.engine.schema.config:get_string(ns) or "uuid"
end

function M.func(input, seg, env)
	if input == (env.uuid_trigger or "uuid") then
		local id = generate_uuid_v4()
		yield_cand(seg, id)
		yield_cand(seg, string.upper(id))
	end
end

return M

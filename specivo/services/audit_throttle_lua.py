"""The Valkey scripts of the audit throttle (:mod:`specivo.services.audit_throttle`).

Each script runs atomically. Times are Valkey's clock (``TIME``), as Unix
seconds with microseconds (``'%.6f'``), so every process agrees on them.

A key's state, besides its window: the count of left-out events, their
address set (at most ``cap - 1`` addresses, the first ones met, plus the
marker ``'+'`` when one was left out), the row template, and the *span*, a
hash of ``first`` and ``last`` (when the left-out events happened) and ``ip``
(the latest address, kept apart from the set so it is never crowded out).

Taking a count (the next row's admission, the sweep's claim of a tail or of
an overflow count) moves what it took into a *claim*: a hash recorded in a
claims index scored by when it is due back. The taker deletes it once its
row is committed (``ACK``); a claim nobody deleted is given back by the
sweep, unless its row was committed (see the module that runs them).
"""

from __future__ import annotations

PRELUDE = """
local function now()
  local t = redis.call('TIME')
  return tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local function stamp(t) return string.format('%.6f', t) end
-- When *window* closes, in whole seconds: now when it is closed, else rounded up, so a window still open
-- always ends after the current second and the sweep never meets it again in the second it moved it.
local function window_end(window)
  local t = redis.call('TIME')
  local left = redis.call('PTTL', window)
  if left <= 0 then return tonumber(t[1]) end
  return math.ceil((tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) + left) / 1000)
end
-- Puts *member* in the due index unless the index is full (cap 0: never); whether it is in.
local function due_add(index, member, score, cap, ttl)
  if cap > 0 and not redis.call('ZSCORE', index, member) and redis.call('ZCARD', index) >= cap then
    return false
  end
  redis.call('ZADD', index, score, member)
  redis.call('EXPIRE', index, ttl)
  return true
end
-- Sets *key* to expire in *ttl* seconds unless it already lives longer (a newer count keeps its own).
local function lengthen(key, ttl)
  if redis.call('TTL', key) < ttl then redis.call('EXPIRE', key, ttl) end
end
-- Adds *ip* (or the marker '+') to the address set: at most cap - 1 addresses, then the marker.
local function add_member(set, ip, cap)
  if ip == '' or redis.call('SISMEMBER', set, ip) == 1 then return end
  local real = redis.call('SCARD', set) - redis.call('SISMEMBER', set, '+')
  if ip ~= '+' and real < cap - 1 then redis.call('SADD', set, ip) else redis.call('SADD', set, '+') end
end
-- Keeps *ip*, seen at *at*, as the latest address unless a newer one is kept; the address it replaces
-- (or *ip* itself, when it is the older one) goes to the set.
local function put_latest(set, span, ip, at, cap)
  if ip == '' then return end
  local current = redis.call('HGET', span, 'ip')
  if at >= tonumber(redis.call('HGET', span, 'last') or '-1') then
    redis.call('HSET', span, 'ip', ip)
    if current and current ~= ip then add_member(set, current, cap) end
  elseif current ~= ip then
    add_member(set, ip, cap)
  end
end
-- Widens the span to [first, last] ('' when not known).
local function widen(span, first, last)
  if first ~= '' then
    local current = redis.call('HGET', span, 'first')
    if not current or tonumber(first) < tonumber(current) then redis.call('HSET', span, 'first', first) end
  end
  if last ~= '' then
    local current = redis.call('HGET', span, 'last')
    if not current or tonumber(last) > tonumber(current) then redis.call('HSET', span, 'last', last) end
  end
end
-- Adds the addresses and the span of some events: set *members*, the *latest* address (seen at *last*).
local function add_events(set, span, members, latest, first, last, cap, ttl)
  for _, ip in ipairs(members) do add_member(set, ip, cap) end
  put_latest(set, span, latest, tonumber(last) or 0, cap)
  widen(span, first, last)
  lengthen(set, ttl)
  lengthen(span, ttl)
end
-- Takes a count with its addresses and span: n (or false), members, latest, first, last.
local function take(count, set, span)
  local n = redis.call('GETDEL', count)
  local members = redis.call('SMEMBERS', set)
  local s = redis.call('HMGET', span, 'ip', 'first', 'last')
  redis.call('DEL', set, span)
  return n, members, s[1] or '', s[2] or '', s[3] or ''
end
-- Adds *n* events to an overflow count; *o* holds its keys: count, addresses, span, event types.
local function overflow(o, event_type, n, ttl, cap, members, latest, first, last)
  redis.call('INCRBY', o[1], n)
  lengthen(o[1], ttl)
  redis.call('SADD', o[4], event_type)
  add_events(o[2], o[3], members, latest, first, last, cap, ttl)
end
-- Records what was taken as the claim *ckey*, due back at *deadline* in *index*, unless the index holds
-- *cap* claims: 1 when recorded, 0 when not (then nothing can give it back).
local function claim(ckey, index, deadline, cap, keep, kind, key, due, ttl, n, members, latest, first, last, row)
  if redis.call('ZCARD', index) >= cap then return 0 end
  redis.call('HSET', ckey, 'kind', kind, 'key', key, 'due', due, 'ttl', tostring(ttl), 'n', tostring(n),
    'ips', cjson.encode(members), 'ip', latest, 'first', first, 'last', last, 'row', row, 'at', stamp(now()))
  redis.call('EXPIRE', ckey, keep)
  redis.call('ZADD', index, deadline, ckey)
  -- Only lengthened: a short-lived (per-address) claim must not cut the index under a longer one.
  lengthen(index, tonumber(keep))
  return 1
end
-- Drops the claim *ckey* when *held* is set: false when it was already gone (given back or acknowledged).
local function release(held, ckey, index)
  if held == '' then return true end
  if redis.call('DEL', ckey) == 0 then return false end
  redis.call('ZREM', index, ckey)
  return true
end
"""

# KEYS: [1] window, [2] count, [3] addresses, [4] row template, [5] span, [6] due index, [7] overflow count,
#       [8] overflow addresses, [9] overflow span, [10] overflow types, [11] claim, [12] claims index.
# ARGV: [1] window mark, [2] window seconds, [3] count TTL, [4] address cap, [5] row template,
#       [6] the event's address for the key or '', [7] the key (its member in the due index), [8] due index TTL,
#       [9] due index cap (0: none), [10] event type, [11] the event's address or '', [12] claim TTL,
#       [13] claims cap, [14] how long a claim record is kept, [15] '1' to count the events left out, '0' not to.
# Written: {count, address set, latest address, first, last, now, claimed} of the events left out since
# the key's last row, all taken (into the claim when the count is not 0). Left out: nil.
# The row template is kept only while a count waits in the due index, so a key without one costs its
# window only. A key the full due index cannot take counts its left-out events in the overflow count.
ADMIT = (
    PRELUDE
    + """
local t = stamp(now())
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
  local n, members, latest, first, last = take(KEYS[2], KEYS[3], KEYS[5])
  redis.call('DEL', KEYS[4])
  redis.call('ZREM', KEYS[6], ARGV[7])
  n = n and tonumber(n) or 0
  local claimed = 0
  if n > 0 then
    claimed = claim(KEYS[11], KEYS[12], tonumber(t) + tonumber(ARGV[12]), tonumber(ARGV[13]), ARGV[14],
      'key', ARGV[7], KEYS[6], ARGV[3], n, members, latest, first, last, ARGV[5])
  end
  return {n, members, latest, first, last, t, claimed}
end
if ARGV[15] == '0' then return false end
local ttl, cap = tonumber(ARGV[3]), tonumber(ARGV[4])
if not due_add(KEYS[6], ARGV[7], window_end(KEYS[1]), tonumber(ARGV[9]), ARGV[8]) then
  overflow({KEYS[7], KEYS[8], KEYS[9], KEYS[10]}, ARGV[10], 1, ttl, cap, {}, ARGV[11], t, t)
  return false
end
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ttl)
add_events(KEYS[3], KEYS[5], {}, ARGV[6], t, t, cap, ttl)
redis.call('SET', KEYS[4], ARGV[5], 'EX', ttl)
return false
"""
)

# KEYS: as ADMIT.
# ARGV: [1] window mark to reopen or '', [2] events to give back, [3] count TTL, [4] address cap,
#       [5] row template, [6] the key, [7] due index TTL, [8] due index cap (0: none), [9] event type,
#       [10] latest address or '', [11] first, [12] last, [13] '1' when the events are held by the claim,
#       [14..] the address set's members.
# 1 when given back; 0 when the claim was already gone (nothing is done then).
# A TTL is only ever lengthened: a newer count of the key keeps its own. When the full due index cannot
# take the key, the events go to the overflow count.
RESTORE = (
    PRELUDE
    + """
if not release(ARGV[13], KEYS[11], KEYS[12]) then return 0 end
if ARGV[1] ~= '' and redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
local n, ttl, cap = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local members = {}
for i = 14, #ARGV do members[#members + 1] = ARGV[i] end
if n > 0 and not due_add(KEYS[6], ARGV[6], window_end(KEYS[1]), tonumber(ARGV[8]), ARGV[7]) then
  overflow({KEYS[7], KEYS[8], KEYS[9], KEYS[10]}, ARGV[9], n, ttl, cap, members, ARGV[10], ARGV[11], ARGV[12])
  return 1
end
if n > 0 then
  redis.call('INCRBY', KEYS[2], n)
  lengthen(KEYS[2], ttl)
  if redis.call('EXISTS', KEYS[4]) == 0 then redis.call('SET', KEYS[4], ARGV[5], 'EX', ttl) end
end
add_events(KEYS[3], KEYS[5], members, ARGV[10], ARGV[11], ARGV[12], cap, ttl)
return 1
"""
)

# KEYS: [1] window, [2] count, [3] addresses, [4] row template, [5] span, [6] due index, [7] claim,
#       [8] claims index.
# ARGV: [1] the key, [2] claim TTL, [3] claims cap, [4] how long a claim record is kept.
# Closed window with a count and a row template: {count, row template, address set, the count's TTL,
# latest address, first, last, claimed}, all taken into the claim. Else nil.
# A window still open moves the key to its end in the due index; a key with nothing to write leaves it.
CLAIM_TAIL = (
    PRELUDE
    + """
if redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('ZADD', KEYS[6], window_end(KEYS[1]), ARGV[1])
  return false
end
redis.call('ZREM', KEYS[6], ARGV[1])
local row = redis.call('GET', KEYS[4])
if not row then return false end
local ttl = redis.call('TTL', KEYS[2])
local n, members, latest, first, last = take(KEYS[2], KEYS[3], KEYS[5])
if not n then return false end
redis.call('DEL', KEYS[4])
local claimed = claim(KEYS[7], KEYS[8], now() + tonumber(ARGV[2]), tonumber(ARGV[3]), ARGV[4],
  'key', ARGV[1], KEYS[6], ttl, n, members, latest, first, last, row)
return {tonumber(n), row, members, ttl, latest, first, last, claimed}
"""
)

# KEYS: [1] overflow count, [2] overflow addresses, [3] overflow span, [4] overflow types, [5] claim,
#       [6] claims index.
# ARGV: [1] the event type, [2] claim TTL, [3] claims cap, [4] how long a claim record is kept, [5] count TTL.
# {count, address set, latest address, first, last, claimed}, all taken into the claim; nil when there is
# none. The type leaves the list either way.
CLAIM_OVERFLOW = (
    PRELUDE
    + """
redis.call('SREM', KEYS[4], ARGV[1])
local n, members, latest, first, last = take(KEYS[1], KEYS[2], KEYS[3])
if not n then return false end
local claimed = claim(KEYS[5], KEYS[6], now() + tonumber(ARGV[2]), tonumber(ARGV[3]), ARGV[4],
  'overflow', ARGV[1], '', ARGV[5], n, members, latest, first, last, '')
return {tonumber(n), members, latest, first, last, claimed}
"""
)

# KEYS: as CLAIM_OVERFLOW.
# ARGV: [1] event type, [2] events, [3] TTL, [4] address cap, [5] latest address or '', [6] first, [7] last,
#       [8] '1' when the events are held by the claim, [9..] the address set's members.
# 1 when given back; 0 when the claim was already gone.
RESTORE_OVERFLOW = (
    PRELUDE
    + """
if not release(ARGV[8], KEYS[5], KEYS[6]) then return 0 end
local members = {}
for i = 9, #ARGV do members[#members + 1] = ARGV[i] end
overflow({KEYS[1], KEYS[2], KEYS[3], KEYS[4]}, ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]),
  members, ARGV[5], ARGV[6], ARGV[7])
return 1
"""
)

# KEYS: [1] claims index, [2..] claims whose rows are stored: drop them. How many were still there.
ACK = """
local dropped = 0
for i = 2, #KEYS do
  redis.call('ZREM', KEYS[1], KEYS[i])
  dropped = dropped + redis.call('DEL', KEYS[i])
end
return dropped
"""

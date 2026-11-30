/* ============================================================
   Live updates: the browser side of the WebSocket layer.

   One socket per tab for a signed-in user. It asks the API for a
   single-use ticket, opens {prefix}/ws/, authenticates, keeps the
   subscriptions of every live component (reference-counted), answers
   the heartbeat, reconnects with backoff, and tells components when to
   refetch. When WebSockets do not get through it degrades to polling.

   Events are thin (ids and field names): a component refetches over
   HTTP when one arrives, and refetches everything it shows on resync.

   Public API (window.spRealtime, created by installRealtime()):

     subscribe(topic, handler, {onRemoved})  -> unsubscribe()
         topic "project:ACME" or "issue:ACME-12"; handler(envelope) for
         every domain event on it; onRemoved(reason) when the server
         refuses or later removes the subscription ("not_found",
         "forbidden", "limit").
     onUser(type, handler)   -> off()   events on the user topic
         ("notification.changed"; "*" for every type).
     onResync(handler)       -> off()   handler({topic}) after every
         reconnect (topic null) and on a server "resync" (its topic, or
         null for everything).
     onPoll(handler)         -> off()   called every 60 s while the tab
         is visible and live updates are not working (state "fallback",
         or "off" because the instance switched them off).
     onState(handler)        -> off()   handler(state) on every change.
     isSubscribed(topic)     -> bool    the server confirmed the
         subscription on the current connection.
     state                              "idle", "connecting", "online",
                                        "reconnecting", "fallback", "off".

   Wire protocol, close codes and limits: wiki "Notifications and Live
   Updates - WebSocket Layer".
   ============================================================ */

export const DEFAULTS = {
    backoffMinMs: 1000,
    backoffMaxMs: 30000,
    fallbackAfterFailures: 5,
    fallbackIntervalMs: 60000,
    deadAfterMs: 60000,
    hiddenCloseMs: 300000,
    rateLimitedDelayMs: 30000,
    // A connection that ends sooner than this after "ready" still counts as
    // a failed attempt, so a server that accepts and drops at once is not
    // hammered at the shortest backoff.
    stableAfterMs: 5000,
    seenIds: 200,
    // The server allows 20 inbound messages per 10 seconds (auth counts).
    sendLimit: 18,
    urgentReserve: 2,   // of sendLimit, kept free for auth and pong
    sendWindowMs: 10000,
};

const PROTOCOL_VERSIONS = [1];
const CONTROL_TYPES = ['ready', 'ping', 'subscribed', 'unsubscribed', 'resync', 'error'];

/** "project:acme" -> "project:ACME"; null for anything that is not a client topic. */
export function normaliseTopic(topic) {
    if (typeof topic !== 'string') return null;
    var at = topic.indexOf(':');
    if (at < 1 || topic.length > 200) return null;
    var kind = topic.slice(0, at).toLowerCase();
    var key = topic.slice(at + 1).trim().toUpperCase();
    if ((kind !== 'project' && kind !== 'issue') || !key) return null;
    return kind + ':' + key;
}

/** Full jitter: a random delay between 0 and min(max, min * 2^attempt). */
export function backoffDelay(attempt, options, random) {
    var cap = Math.min(options.backoffMaxMs, options.backoffMinMs * Math.pow(2, Math.max(0, attempt)));
    return Math.floor(random() * cap);
}

function callSafely(fn, args, log) {
    try {
        fn.apply(null, args);
    } catch (err) {
        log.error('Live updates: a handler failed', err);
    }
}

/**
 * The client, with every outside dependency passed in so it can be driven
 * without a browser:
 *   env.WebSocket, env.socketUrl(), env.fetchTicket() -> Promise<Response>,
 *   env.setTimeout, env.clearTimeout, env.now(), env.random(),
 *   env.isHidden(), env.console, env.options (overrides DEFAULTS).
 */
export function createRealtime(env) {
    var options = Object.assign({}, DEFAULTS, env.options || {});
    var log = env.console || console;

    var state = 'idle';
    var stateHandlers = new Set();
    var topics = new Map();        // topic -> {handlers: Set, removed: Set, active: bool}
    var userHandlers = new Map();  // type -> Set
    var resyncHandlers = new Set();
    var pollHandlers = new Set();
    var seen = new Map();          // event id -> Set of handlers already called

    var ws = null;
    var ready = false;
    var started = false;
    var stopped = false;           // signed out, replaced, or switched off: no more sockets
    var failures = 0;              // failed attempts since the last connection that lasted
    var authRetried = false;       // a 4401 already got its one fresh ticket
    var wasOnline = false;         // a later "ready" is a reconnect and resyncs
    var suspended = false;         // closed because the tab was hidden
    var needsResync = false;       // the next "ready" must tell components to refetch
    var readyAt = 0;
    var pollWhenOff = false;
    var generation = 0;            // bumps on every attempt, so stale callbacks do nothing
    var timers = {retry: null, dead: null, hidden: null, poll: null, flush: null};
    var outbox = [];
    var sentAt = [];
    var lastPollAt = 0;

    function clear(name) {
        if (timers[name] !== null) {
            env.clearTimeout(timers[name]);
            timers[name] = null;
        }
    }

    function setState(next) {
        if (state === next) return;
        state = next;
        stateHandlers.forEach(function (fn) { callSafely(fn, [next], log); });
        syncPolling();
    }

    // ---- polling (fallback, or switched off by the instance) -------------

    function pollingWanted() {
        return state === 'fallback' || (state === 'off' && pollWhenOff);
    }

    function runPoll() {
        lastPollAt = env.now();
        pollHandlers.forEach(function (fn) { callSafely(fn, [], log); });
    }

    function schedulePoll() {
        clear('poll');
        timers.poll = env.setTimeout(function () {
            timers.poll = null;
            if (!pollingWanted()) return;
            if (!env.isHidden()) runPoll();
            schedulePoll();
        }, options.fallbackIntervalMs);
    }

    function syncPolling() {
        if (!pollingWanted()) {
            clear('poll');
            return;
        }
        if (timers.poll === null) {
            // Entering a polling state: the socket was not delivering, so the
            // data on the page may be stale already.
            if (!env.isHidden()) runPoll();
            schedulePoll();
        }
    }

    // ---- sending, within the server's inbound rate limit -----------------

    function flush() {
        clear('flush');
        var now = env.now();
        sentAt = sentAt.filter(function (t) { return now - t < options.sendWindowMs; });
        var socket = ws;
        if (!socket || socket.readyState !== 1) return;
        while (outbox.length) {
            // Ordinary messages leave headroom in the window for urgent ones.
            var cap = outbox[0].urgent ? options.sendLimit : options.sendLimit - options.urgentReserve;
            if (sentAt.length >= cap) break;
            socket.send(JSON.stringify(outbox.shift().message));
            sentAt.push(now);
        }
        if (outbox.length) {
            var wait = options.sendWindowMs - (now - sentAt[0]) + 10;
            timers.flush = env.setTimeout(flush, Math.max(10, wait));
        }
    }

    /**
     * Queue a message. `urgent` ones (auth, pong) jump the queue, so a batch
     * of re-subscribes never delays the authentication or a heartbeat answer.
     */
    function send(type, payload, urgent) {
        var message = {v: 1, type: type};
        if (payload) message.payload = payload;
        var item = {message: message, urgent: !!urgent};
        if (urgent) {
            // Behind earlier urgent messages (auth before a pong), ahead of the rest.
            var at = 0;
            while (at < outbox.length && outbox[at].urgent) at += 1;
            outbox.splice(at, 0, item);
        } else {
            outbox.push(item);
        }
        flush();
    }

    // ---- connecting ------------------------------------------------------

    function closeSocket() {
        clear('dead');
        clear('flush');
        outbox = [];
        // The server counts inbound messages per connection.
        sentAt = [];
        ready = false;
        topics.forEach(function (entry) { entry.active = false; });
        if (ws) {
            var old = ws;
            ws = null;
            old.onopen = old.onmessage = old.onclose = old.onerror = null;
            try {
                old.close(1000);
            } catch (_e) {}
        }
    }

    function stop(finalState) {
        stopped = true;
        clear('retry');
        clear('hidden');
        closeSocket();
        setState(finalState);
    }

    function scheduleRetry(delay) {
        clear('retry');
        timers.retry = env.setTimeout(function () {
            timers.retry = null;
            connect();
        }, delay);
    }

    /** A connection attempt failed, or a live connection ended. */
    function failed(delayOverride) {
        closeSocket();
        if (stopped || suspended) return;
        failures += 1;
        if (state === 'fallback' || failures >= options.fallbackAfterFailures) {
            setState('fallback');
            scheduleRetry(options.fallbackIntervalMs);
            return;
        }
        setState(wasOnline ? 'reconnecting' : 'connecting');
        var delay = backoffDelay(failures - 1, options, env.random);
        scheduleRetry(delayOverride === undefined ? delay : Math.max(delay, delayOverride));
    }

    function ticketFailed(status) {
        if (status === 404) {
            // Live updates are switched off on this instance: poll, never retry.
            pollWhenOff = true;
            stop('off');
        } else if (status === 401 || status === 403) {
            // Signed out (or not a browser session): nothing to poll for either.
            stop('off');
        } else if (status === 429) {
            failed(options.rateLimitedDelayMs);
        } else {
            failed();
        }
    }

    function connect() {
        if (stopped || ws) return;
        clear('retry');
        var attempt = ++generation;
        if (state === 'idle') setState('connecting');
        Promise.resolve()
            .then(function () { return env.fetchTicket(); })
            .then(function (res) {
                if (attempt !== generation || stopped || suspended) return null;
                if (!res.ok) {
                    ticketFailed(res.status);
                    return null;
                }
                return res.json();
            })
            .then(function (data) {
                if (!data || attempt !== generation || stopped || suspended) return;
                if (!data.ticket) {
                    failed();
                    return;
                }
                openSocket(data.ticket, attempt);
            })
            .catch(function () {
                if (attempt === generation && !stopped && !suspended) failed();
            });
    }

    function openSocket(ticket, attempt) {
        var socket;
        try {
            socket = new env.WebSocket(env.socketUrl());
        } catch (_e) {
            failed();
            return;
        }
        ws = socket;
        // Also covers a handshake that never completes.
        armDeadTimer();
        socket.onopen = function () {
            if (attempt !== generation) return;
            send('auth', {ticket: ticket, versions: PROTOCOL_VERSIONS}, true);
            armDeadTimer();
        };
        socket.onmessage = function (event) {
            if (attempt === generation) receive(event.data);
        };
        socket.onerror = function () {};
        socket.onclose = function (event) {
            if (attempt === generation && ws === socket) closed(event.code);
        };
    }

    function armDeadTimer() {
        clear('dead');
        timers.dead = env.setTimeout(function () {
            timers.dead = null;
            // No message for too long: the connection is dead even if the
            // browser has not noticed. Treat it like a slow-consumer close.
            closed(4408);
        }, options.deadAfterMs);
    }

    /** The socket closed with `code` (or was declared dead). */
    function closed(code) {
        if (ready) {
            needsResync = true;
            // Only a connection that lasted counts as a success: one that
            // ends right after "ready" stays a failed attempt, so a server
            // that accepts and drops at once leads to backoff and fallback,
            // and a quick 4401 does not earn another immediate ticket.
            if (env.now() - readyAt >= options.stableAfterMs) {
                failures = 0;
                authRetried = false;
            }
        }
        if (code === 4409) {
            // A newer connection of this user replaced this one: stop here,
            // keep the page fresh by polling.
            stopped = true;
            clear('retry');
            closeSocket();
            setState('fallback');
            return;
        }
        if (code === 4401) {
            if (!authRetried) {
                // Ask for exactly one new ticket; a 401 on it stops the client.
                authRetried = true;
                closeSocket();
                setState(wasOnline ? 'reconnecting' : 'connecting');
                connect();
                return;
            }
        } else if (code === 4400) {
            log.warn('Live updates: the server refused a message (close 4400)');
        }
        failed(code === 4429 ? options.rateLimitedDelayMs : undefined);
    }

    // ---- receiving -------------------------------------------------------

    function receive(raw) {
        armDeadTimer();
        var message;
        try {
            message = JSON.parse(raw);
        } catch (_e) {
            return;
        }
        if (!message || typeof message.type !== 'string') return;
        if (CONTROL_TYPES.indexOf(message.type) >= 0) {
            control(message);
        } else {
            dispatch(message);
        }
    }

    function control(message) {
        var payload = message.payload || {};
        switch (message.type) {
        case 'ping':
            send('pong', null, true);
            break;
        case 'ready':
            onReady();
            break;
        case 'subscribed':
        case 'unsubscribed':
            if (payload.reason) removed(payload.topic, payload.reason);
            else if (message.type === 'subscribed') confirmed(payload.topic);
            break;
        case 'resync':
            resync(normaliseTopic(payload.topic) || null);
            break;
        case 'error':
            log.warn('Live updates: server error', payload.code);
            break;
        default:
            break;
        }
    }

    function onReady() {
        // Anything but a clean first connect resyncs: after a drop, a hidden
        // tab, or failed attempts, the page may have missed events.
        var reconnect = needsResync || wasOnline || failures > 0 || state === 'fallback';
        ready = true;
        readyAt = env.now();
        needsResync = false;
        wasOnline = true;
        setState('online');
        topics.forEach(function (entry, topic) {
            entry.active = true;
            entry.confirmed = false;
            send('subscribe', {topic: topic});
        });
        if (reconnect) resync(null);
    }

    function resync(topic) {
        resyncHandlers.forEach(function (fn) { callSafely(fn, [{topic: topic}], log); });
    }

    function confirmed(topic) {
        var entry = topics.get(normaliseTopic(topic));
        if (entry && entry.active) entry.confirmed = true;
    }

    function removed(topic, reason) {
        var entry = topics.get(normaliseTopic(topic));
        if (!entry) return;
        entry.active = false;
        entry.confirmed = false;
        entry.removed.forEach(function (fn) { callSafely(fn, [reason], log); });
    }

    /** Handlers already called for this event id (a duplicate reaches none of them again). */
    function seenHandlers(id) {
        var calledFor = seen.get(id);
        if (!calledFor) {
            calledFor = new Set();
            seen.set(id, calledFor);
            if (seen.size > options.seenIds) {
                seen.delete(seen.keys().next().value);
            }
        }
        return calledFor;
    }

    function dispatch(message) {
        var handlers = [];
        if (message.topic) {
            var entry = topics.get(normaliseTopic(message.topic));
            if (entry) handlers = Array.from(entry.handlers);
        } else {
            handlers = Array.from(userHandlers.get(message.type) || [])
                .concat(Array.from(userHandlers.get('*') || []));
        }
        // The hub sends an event once per matching subscription, with the
        // same id: each handler sees it once, however many topics it matched.
        var calledFor = message.id ? seenHandlers(message.id) : new Set();
        handlers.forEach(function (fn) {
            if (calledFor.has(fn)) return;
            calledFor.add(fn);
            callSafely(fn, [message], log);
        });
    }

    // ---- tab visibility --------------------------------------------------

    function visibilityChanged() {
        if (env.isHidden()) {
            if (timers.hidden === null && !stopped) {
                timers.hidden = env.setTimeout(suspend, options.hiddenCloseMs);
            }
            return;
        }
        clear('hidden');
        if (suspended && !stopped) {
            suspended = false;
            connect();
        }
        if (pollingWanted() && env.now() - lastPollAt >= options.fallbackIntervalMs) {
            runPoll();
            schedulePoll();
        }
    }

    /** The tab has been hidden for a while: let the socket go until it is shown again. */
    function suspend() {
        timers.hidden = null;
        if (stopped) return;
        suspended = true;
        needsResync = true;
        generation += 1;
        clear('retry');
        closeSocket();
        if (state !== 'fallback') setState('connecting');
    }

    // ---- public API --------------------------------------------------------

    function addTo(set, handler) {
        set.add(handler);
        return function () { set.delete(handler); };
    }

    return {
        get state() { return state; },

        /** Start connecting (once). */
        start: function () {
            if (started) return;
            started = true;
            connect();
        },

        /** The instance has live updates switched off: poll, never connect. */
        disable: function () {
            started = true;
            pollWhenOff = true;
            stop('off');
        },

        visibilityChanged: visibilityChanged,

        subscribe: function (topic, handler, opts) {
            var name = normaliseTopic(topic);
            if (!name || typeof handler !== 'function') {
                throw new Error('spRealtime.subscribe: invalid topic or handler');
            }
            var entry = topics.get(name);
            if (!entry) {
                entry = {handlers: new Set(), removed: new Set(), active: false, confirmed: false};
                topics.set(name, entry);
                if (ready) {
                    entry.active = true;
                    send('subscribe', {topic: name});
                }
            }
            entry.handlers.add(handler);
            var onRemoved = opts && opts.onRemoved;
            if (typeof onRemoved === 'function') entry.removed.add(onRemoved);
            var done = false;
            return function unsubscribe() {
                if (done) return;
                done = true;
                entry.handlers.delete(handler);
                if (onRemoved) entry.removed.delete(onRemoved);
                if (entry.handlers.size === 0 && topics.get(name) === entry) {
                    topics.delete(name);
                    if (ready && entry.active) send('unsubscribe', {topic: name});
                }
            };
        },

        onUser: function (type, handler) {
            if (!userHandlers.has(type)) userHandlers.set(type, new Set());
            return addTo(userHandlers.get(type), handler);
        },

        onResync: function (handler) { return addTo(resyncHandlers, handler); },

        onPoll: function (handler) { return addTo(pollHandlers, handler); },

        onState: function (handler) { return addTo(stateHandlers, handler); },

        /** Topics with at least one handler (for tests and debugging). */
        topics: function () { return Array.from(topics.keys()); },
        isSubscribed: function (topic) {
            var entry = topics.get(normaliseTopic(topic));
            return !!(ready && entry && entry.active && entry.confirmed);
        },
    };
}

/**
 * Create window.spRealtime for this page and start it once the page has
 * loaded and the browser is idle. <meta name="sp-realtime"> decides:
 * absent (anonymous visitor) -> the client stays idle and opens nothing;
 * "0" (the instance switched live updates off) -> state "off", polling;
 * "1" -> connect.
 */
export function installRealtime(win) {
    var doc = win.document;
    var meta = doc.querySelector('meta[name="sp-realtime"]');
    var client = createRealtime({
        WebSocket: win.WebSocket,
        socketUrl: function () {
            var scheme = win.location.protocol === 'https:' ? 'wss:' : 'ws:';
            return scheme + '//' + win.location.host + win.spUrl('/ws/');
        },
        fetchTicket: function () {
            return win.spFetch('/api/v1/realtime/ticket/', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {Accept: 'application/json'},
            });
        },
        setTimeout: function (fn, ms) { return win.setTimeout(fn, ms); },
        clearTimeout: function (id) { win.clearTimeout(id); },
        now: function () { return Date.now(); },
        random: Math.random,
        isHidden: function () { return doc.visibilityState === 'hidden'; },
        console: win.console,
        // Test hook: Playwright sets window.spRealtimeOptions in an init
        // script to shorten the timings; pages never set it.
        options: win.spRealtimeOptions,
    });
    win.spRealtime = client;

    var mode = meta ? meta.getAttribute('content') : null;
    if (mode === '0') {
        client.disable();
    } else if (mode === '1') {
        doc.addEventListener('visibilitychange', client.visibilityChanged);
        var begin = function () {
            if (typeof win.requestIdleCallback === 'function') {
                win.requestIdleCallback(client.start, {timeout: 2000});
            } else {
                win.setTimeout(client.start, 200);
            }
        };
        if (doc.readyState === 'complete') {
            begin();
        } else {
            win.addEventListener('load', begin, {once: true});
        }
    }
    return client;
}

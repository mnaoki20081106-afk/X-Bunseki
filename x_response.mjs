// Compatibility boundary for X's undocumented web responses. Never infer a
// missing measurement as zero, and never traverse quoted/retweeted posts.
export class CollectorError extends Error {
  constructor(code) { super(code); this.code = code; }
}

export function responseError(status, body) {
  const codes = (Array.isArray(body?.errors) ? body.errors : []).map(e => Number(e.code));
  if (status === 401 || codes.some(c => [32, 89, 215].includes(c))) return 'session_expired';
  if (codes.some(c => [64, 326].includes(c))) return 'account_restricted';
  // X answers search for a suspended/limited account with HTTP 200 and e.g.
  // "ProductDisabled: Closed gate ... (LatestTabSrpDenySuspendedUsers)".
  const messages = (Array.isArray(body?.errors) ? body.errors : []).map(e => String(e?.message || ''));
  if (messages.some(m => /DenySuspendedUsers/.test(m))) return 'account_restricted';
  if (status === 429 || codes.includes(88)) return 'rate_limited';
  if (status === 403) return 'access_denied';
  if ([400, 404, 410, 422].includes(status)) return 'schema_changed';
  if (status >= 500) return 'upstream_error';
  if (status >= 400 || codes.length || body?.errors?.length) return 'request_failed';
  return null;
}

// X rejects a GraphQL read with "(336) The following features cannot be null: a, b"
// when it starts requiring a feature flag the client does not send yet. Sending those
// flags as true is what maintained scrapers do (twscrape #339), so one such change no
// longer stops the whole collection. Names are validated before they are echoed back.
const FEATURE_NAME = /^[A-Za-z0-9_]{3,100}$/;
export function missingFeatures(body) {
  const names = [];
  for (const e of Array.isArray(body?.errors) ? body.errors : []) {
    const m = /The following features cannot be null: ([^;]+)/.exec(String(e?.message || ''));
    if (!m) continue;
    for (const raw of m[1].split(',')) {
      const name = raw.trim();
      if (FEATURE_NAME.test(name)) names.push(name);
    }
  }
  return [...new Set(names)].slice(0, 20);
}

// Returns the request with `names` forced to true in its features, or null when it
// has nothing to change (already true / not a features request), so a caller can
// never retry the identical request in a loop.
export function withFeatures(url, init, names) {
  if (!names.length) return null;
  const set = (features) => {
    const next = { ...(features && typeof features === 'object' && !Array.isArray(features) ? features : {}) };
    let changed = false;
    for (const name of names) if (next[name] !== true) { next[name] = true; changed = true; }
    return changed ? next : null;
  };
  try {
    if ((init?.method || 'GET').toUpperCase() === 'POST') {
      const body = JSON.parse(String(init.body || '{}'));
      const features = set(body.features);
      return features ? { url, init: { ...init, body: JSON.stringify({ ...body, features }) } } : null;
    }
    const u = new URL(String(url));
    const features = set(JSON.parse(u.searchParams.get('features') || '{}'));
    if (!features) return null;
    u.searchParams.set('features', JSON.stringify(features));
    return { url: u.toString(), init };
  } catch { return null; }
}

function count(value) {
  if (value == null || value === '' || typeof value === 'boolean') return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 0 ? n : null;
}

// Photos / videos / GIFs attached to the post itself. Quoted and retweeted
// posts live under other keys and are intentionally never read here.
// Only X's own image CDN is accepted: the URLs end up on public dashboards, so a
// malformed or hostile payload must never be able to place an arbitrary host there.
// For videos and GIFs media_url_https is the still thumbnail, never the stream.
const MEDIA_HOST = 'pbs.twimg.com';
const MEDIA_LIMIT = 4;
const MEDIA_TYPES = new Set(['photo', 'video', 'animated_gif']);

function mediaUrl(value) {
  if (typeof value !== 'string') return null;
  try {
    const u = new URL(value);
    if (u.protocol !== 'https:' || u.hostname !== MEDIA_HOST || u.username || u.password || u.port) return null;
    return `${u.origin}${u.pathname}`; // drop query/fragment; the UI adds its own size hint
  } catch { return null; }
}

function mediaList(lg) {
  // extended_entities carries every attachment; entities.media only the first.
  const raw = lg?.extended_entities?.media ?? lg?.entities?.media;
  return Array.isArray(raw) ? raw : [];
}

export function extractMedia(lg) {
  const out = [];
  for (const m of mediaList(lg)) {
    if (!MEDIA_TYPES.has(m?.type)) continue;
    const url = mediaUrl(m.media_url_https);
    if (!url) continue;
    const item = { type: m.type, url };
    const w = count(m.original_info?.width), h = count(m.original_info?.height);
    if (w && h) { item.w = w; item.h = h; }
    const ms = m.type === 'photo' ? null : count(m.video_info?.duration_millis);
    if (ms) item.duration_ms = ms;
    const alt = typeof m.ext_alt_text === 'string' ? m.ext_alt_text.trim().slice(0, 200) : '';
    if (alt) item.alt = alt;
    out.push(item);
    if (out.length >= MEDIA_LIMIT) break;
  }
  return out;
}

// X flags adult/violent media on the post (possibly_sensitive) and on each
// attachment (sensitive_media_warning). Dashboards blur these until tapped.
export function isSensitiveMedia(lg, media) {
  if (!media.length) return false;
  if (lg?.possibly_sensitive === true) return true;
  return mediaList(lg).some(m => m?.sensitive_media_warning
    && Object.values(m.sensitive_media_warning).some(v => v === true));
}

export function normalizeTweet(value) {
  let r = value;
  for (let i = 0; i < 6 && r && !r.legacy; i++) r = r.tweet ?? r.result;
  const lg = r?.legacy;
  const id = r?.rest_id ?? lg?.id_str;
  if (!lg || typeof id !== 'string' || !/^\d+$/.test(id)) return null;
  const user = r.core?.user_results?.result;
  const postedAt = lg.created_at;
  if (!postedAt || !Number.isFinite(Date.parse(postedAt))) return null;
  const metrics = {
    likes: count(lg.favorite_count), retweets: count(lg.retweet_count),
    replies: count(lg.reply_count), quotes: count(lg.quote_count),
    bookmarks: count(lg.bookmark_count), impressions: count(r.views?.count),
  };
  // The pipeline uses all six metrics for velocity and learning. An incomplete
  // observation must be skipped, rather than poisoning its time series.
  if (Object.values(metrics).some(n => n === null)) return null;
  // Media is display-only: a missing or unexpected shape yields [] and never
  // invalidates the observation that the metrics above already qualify.
  const media = extractMedia(lg);
  return {
    post_id: id,
    author_handle: user?.legacy?.screen_name || user?.core?.screen_name || '',
    author_name: user?.legacy?.name || user?.core?.name || '',
    posted_at: new Date(postedAt).toISOString(),
    text_snippet: (lg.full_text || '').slice(0, 280),
    url: `https://x.com/i/status/${id}`,
    media,
    sensitive: isSensitiveMedia(lg, media),
    ...metrics,
  };
}

export function parseTimeline(body, operation) {
  const root = operation === 'SearchTimeline'
    ? body?.data?.search_by_raw_query?.search_timeline?.timeline
    : body?.data?.threaded_conversation_with_injections_v2;
  if (!Array.isArray(root?.instructions)) throw new CollectorError('schema_changed');
  const tweets = new Map();
  let candidates = 0, invalid = 0, unavailable = 0;
  function visit(node, depth = 0) {
    if (!node || typeof node !== 'object' || depth > 12) return;
    if (node.tweet_results) {
      const result = node.tweet_results.result;
      if (['TweetTombstone', 'TweetUnavailable'].includes(result?.__typename)) {
        unavailable++;
        return;
      }
      candidates++;
      const tweet = normalizeTweet(result);
      if (tweet) tweets.set(tweet.post_id, tweet);
      else invalid++;
      return;
    }
    // Only timeline containers: do not recursively collect quoted tweets,
    // user metadata, recommendations, or other unrelated payload fields.
    for (const key of ['entries', 'entry', 'content', 'itemContent', 'items', 'moduleItems', 'item']) {
      const value = node[key];
      if (Array.isArray(value)) value.forEach(v => visit(v, depth + 1));
      else visit(value, depth + 1);
    }
  }
  for (const instruction of root.instructions) visit(instruction);
  return { tweets: [...tweets.values()], candidates, invalid, unavailable };
}

// A rate limit stops only that operation. Authentication/account failures stop
// all operations. Search schema failures stop SearchTimeline, while a single
// TweetDetail schema failure remains post-local so later watchlist items can run.
// A fresh scheduled run can retry; no rapid retry loop here.
export function createRequestGuard({ schemaFailureThreshold = 3 } = {}) {
  let globalError = null;
  const blocked = new Map();
  const schemaStreak = new Map();
  let detailSchemaFailures = 0;
  const failures = {};
  return {
    failures,
    check(operation) {
      const code = globalError || blocked.get(operation);
      if (code) throw new CollectorError(code);
    },
    succeed(operation) {
      // A valid response between mismatches is strong evidence that X has not
      // globally changed the operation schema. Only consecutive mismatches are
      // allowed to trip the circuit breaker.
      schemaStreak.set(operation, 0);
    },
    fail(operation, code) {
      failures[code] = (failures[code] || 0) + 1;
      // Search-only suspension gate: TweetDetail keeps working for the same
      // session, so block search instead of every operation.
      if (code === 'account_restricted' && operation === 'SearchTimeline') {
        blocked.set(operation, code);
        return;
      }
      if (['session_expired', 'account_restricted', 'access_denied'].includes(code)) {
        globalError = code;
        return;
      }
      if (code === 'rate_limited') {
        blocked.set(operation, code);
        return;
      }
      if (code === 'schema_changed' && operation === 'SearchTimeline') {
        const streak = (schemaStreak.get(operation) || 0) + 1;
        schemaStreak.set(operation, streak);
        if (streak >= schemaFailureThreshold) blocked.set(operation, code);
        return;
      }
      if (code === 'schema_changed' && operation === 'TweetDetail') {
        detailSchemaFailures++;
        return;
      }
      if (code !== 'schema_changed') schemaStreak.set(operation, 0);
    },
    get primaryError() {
      if (globalError) return globalError;
      const blockedCodes = [...blocked.values()];
      if (blockedCodes.includes('account_restricted')) return 'account_restricted';
      if (blockedCodes.includes('rate_limited')) return 'rate_limited';
      if (blockedCodes.includes('schema_changed')) return 'schema_changed';
      if (detailSchemaFailures) return 'schema_changed';
      const ordinary = ['upstream_error', 'request_failed', 'network_error']
        .find(code => failures[code]);
      if (ordinary) return ordinary;
      // One isolated SearchTimeline shape mismatch is reported as a generic
      // partial request failure. Calling it a global X schema change after one
      // response is misleading when later search responses still parse normally.
      return failures.schema_changed ? 'request_failed' : null;
    },
  };
}

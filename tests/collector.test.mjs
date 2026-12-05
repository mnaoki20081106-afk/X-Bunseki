import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { createRequestGuard, extractMedia, missingFeatures, normalizeTweet, parseTimeline, responseError, withFeatures } from '../x_response.mjs';
import { discoverQueryIds, extractQueryIds, queryIdOverrides } from '../x_query_ids.mjs';
import { tweet, timeline } from './collector-fixtures.mjs';

test('normalizes wrapped tweets, core user and exact metrics', () => {
  const t = normalizeTweet({ result: { tweet: tweet() } });
  assert.equal(t.author_name, 'Author');
  assert.equal(t.impressions, 50000);
  assert.equal(t.quotes, 5);
  assert.equal(t.posted_at, '2026-09-22T10:00:00.000Z');
  const zero = tweet(); zero.views.count = '0';
  assert.equal(normalizeTweet(zero).impressions, 0);
  for (const invalid of [null, '', -1, Infinity, true, 'bad']) {
    const t = tweet(); t.views.count = invalid;
    assert.equal(normalizeTweet(t), null);
  }
  const undated = tweet(); delete undated.legacy.created_at;
  assert.equal(normalizeTweet(undated), null, 'never invent posting time');
});

const photo = (n, extra = {}) => ({
  type: 'photo', media_url_https: `https://pbs.twimg.com/media/IMG${n}.jpg`,
  original_info: { width: 1200, height: 800 }, ...extra,
});
function withMedia(media, legacy = {}) {
  const t = tweet(); t.legacy.extended_entities = { media }; Object.assign(t.legacy, legacy); return t;
}

test('attached photos are collected with size and alt text, capped at four', () => {
  const t = normalizeTweet(withMedia([
    photo(1, { ext_alt_text: ' 現場の写真 ' }), photo(2), photo(3), photo(4), photo(5),
  ]));
  assert.equal(t.media.length, 4);
  assert.deepEqual(t.media[0], {
    type: 'photo', url: 'https://pbs.twimg.com/media/IMG1.jpg', w: 1200, h: 800, alt: '現場の写真',
  });
  assert.equal(t.sensitive, false);
});

test('video and GIF keep only the still thumbnail plus duration', () => {
  const t = normalizeTweet(withMedia([
    { type: 'video', media_url_https: 'https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg',
      original_info: { width: 1280, height: 720 },
      video_info: { duration_millis: 12345, variants: [{ url: 'https://video.twimg.com/x.mp4' }] } },
    { type: 'animated_gif', media_url_https: 'https://pbs.twimg.com/tweet_video_thumb/g.jpg',
      video_info: { duration_millis: 0 } },
  ]));
  assert.deepEqual(t.media.map(m => m.type), ['video', 'animated_gif']);
  assert.equal(t.media[0].duration_ms, 12345);
  assert.equal(t.media[1].duration_ms, undefined, 'zero/unknown duration is omitted, not invented');
  assert.ok(!JSON.stringify(t.media).includes('video.twimg.com'), 'stream URLs are never stored');
});

test('only X\'s own https image CDN is accepted and query strings are dropped', () => {
  const m = extractMedia({ extended_entities: { media: [
    photo(1, { media_url_https: 'https://evil.example/media/a.jpg' }),
    photo(2, { media_url_https: 'http://pbs.twimg.com/media/b.jpg' }),
    photo(3, { media_url_https: 'https://pbs.twimg.com.evil.example/media/c.jpg' }),
    photo(4, { media_url_https: 'https://user:pw@pbs.twimg.com/media/d.jpg' }),
    photo(5, { media_url_https: 'https://pbs.twimg.com:8443/media/e.jpg' }),
    photo(6, { media_url_https: 'javascript:alert(1)' }),
    photo(7, { media_url_https: 'https://pbs.twimg.com/media/ok.jpg?name=orig#x' }),
    { type: 'poll', media_url_https: 'https://pbs.twimg.com/media/f.jpg' },
  ] } });
  assert.deepEqual(m.map(x => x.url), ['https://pbs.twimg.com/media/ok.jpg']);
});

test('sensitive flag comes from the post or from a per-media warning', () => {
  assert.equal(normalizeTweet(withMedia([photo(1)], { possibly_sensitive: true })).sensitive, true);
  const warned = photo(1, { sensitive_media_warning: { adult_content: false, graphic_violence: true, other: false } });
  assert.equal(normalizeTweet(withMedia([warned])).sensitive, true);
  const clear = photo(1, { sensitive_media_warning: { adult_content: false, graphic_violence: false, other: false } });
  assert.equal(normalizeTweet(withMedia([clear])).sensitive, false);
  assert.equal(normalizeTweet(withMedia([], { possibly_sensitive: true })).sensitive, false,
    'nothing to blur when the post has no media');
});

test('falls back to entities.media and tolerates a missing or odd media shape', () => {
  const t = tweet(); t.legacy.entities = { media: [photo(9)] };
  assert.equal(normalizeTweet(t).media[0].url, 'https://pbs.twimg.com/media/IMG9.jpg');
  for (const odd of [undefined, null, 'x', {}, { media: 'x' }, { media: [null, 1, {}] }]) {
    const u = tweet(); u.legacy.extended_entities = odd;
    const n = normalizeTweet(u);
    assert.ok(n, 'media shape must never invalidate an otherwise valid observation');
    assert.deepEqual(n.media, []);
  }
  assert.deepEqual(normalizeTweet(tweet()).media, []);
});

test('media of a quoted post is not attributed to the quoting post', () => {
  const t = tweet();
  t.quoted_status_result = { result: withMedia([photo(1)]) };
  t.legacy.quoted_status_permalink = { url: 'https://t.co/x' };
  assert.deepEqual(normalizeTweet(t).media, []);
});

test('missing-feature errors are parsed, validated and applied to GET and POST requests', () => {
  const body = { errors: [{ code: 336, message: 'The following features cannot be null: flag_a, flag_b, bad name!, x"y' }] };
  assert.deepEqual(missingFeatures(body), ['flag_a', 'flag_b'], 'only plain identifiers are ever echoed back');
  for (const none of [undefined, {}, { errors: [] }, { errors: [{ message: 'Rate limit exceeded' }] }]) {
    assert.deepEqual(missingFeatures(none), []);
  }
  const get = withFeatures('https://x.com/i/api/graphql/q/SearchTimeline?variables=%7B%7D&features=%7B%22keep%22%3Afalse%7D',
    { method: 'GET', headers: { h: '1' } }, ['flag_a']);
  assert.deepEqual(JSON.parse(new URL(get.url).searchParams.get('features')), { keep: false, flag_a: true });
  assert.deepEqual(get.init, { method: 'GET', headers: { h: '1' } }, 'headers (incl. transaction id) are untouched');
  const post = withFeatures('https://x.com/q', { method: 'POST', body: JSON.stringify({ variables: { a: 1 }, features: { keep: false } }) }, ['flag_a']);
  assert.deepEqual(JSON.parse(post.init.body), { variables: { a: 1 }, features: { keep: false, flag_a: true } });
  assert.equal(withFeatures(get.url, get.init, ['flag_a']), null, 'already true: never retry the identical request');
  assert.equal(withFeatures('https://x.com/q', { method: 'POST', body: 'not json' }, ['flag_a']), null);
  assert.equal(withFeatures('https://x.com/q', { method: 'GET' }, []), null);
});

test('supports single-entry and module timeline variants without collecting quotes', () => {
  const t = tweet(); t.quoted_status_result = { result: tweet('999') };
  const body = timeline([]);
  body.data.search_by_raw_query.search_timeline.timeline.instructions = [
    { entry: { content: { itemContent: { tweet_results: { result: t } } } } },
    { moduleItems: [{ item: { itemContent: { tweet_results: { result: tweet('456') } } } }] },
  ];
  assert.deepEqual(parseTimeline(body, 'SearchTimeline').tweets.map(t => t.post_id), ['123', '456']);
  assert.throws(() => parseTimeline({}, 'SearchTimeline'), /schema_changed/);
  assert.equal(parseTimeline(timeline([]), 'SearchTimeline').tweets.length, 0);
  const removed = parseTimeline(timeline([{ __typename: 'TweetTombstone' }], 'TweetDetail'), 'TweetDetail');
  assert.equal(removed.unavailable, 1);
  assert.equal(removed.invalid, 0, 'deleted posts must not stop all detail requests');
});

test('distinguishes auth, restrictions, rate limits and request failures', () => {
  assert.equal(responseError(200, { errors: [{ code: 89 }] }), 'session_expired');
  assert.equal(responseError(403, {}), 'access_denied');
  assert.equal(responseError(200, { errors: [{ code: 326 }] }), 'account_restricted');
  assert.equal(responseError(200, { errors: [{ message: 'InvalidArgument: ProductDisabled: Closed gate stopped execution of the pipeline (LatestTabSrpDenySuspendedUsers)' }] }), 'account_restricted');
  assert.equal(responseError(429, {}), 'rate_limited');
  assert.equal(responseError(200, { errors: [{ code: 88 }] }), 'rate_limited');
  assert.equal(responseError(404, {}), 'schema_changed');
  assert.equal(responseError(503, {}), 'upstream_error');
});

test('rate guard isolates operations; schema breaker needs consecutive search mismatches; auth stops both', () => {
  const guard = createRequestGuard();
  guard.fail('SearchTimeline', 'rate_limited');
  assert.throws(() => guard.check('SearchTimeline'), /rate_limited/);
  guard.check('TweetDetail');

  const detailGuard = createRequestGuard();
  detailGuard.fail('TweetDetail', 'schema_changed');
  assert.doesNotThrow(() => detailGuard.check('TweetDetail'));

  const searchGuard = createRequestGuard();
  searchGuard.fail('SearchTimeline', 'schema_changed');
  assert.doesNotThrow(() => searchGuard.check('SearchTimeline'));
  searchGuard.succeed('SearchTimeline');
  searchGuard.fail('SearchTimeline', 'schema_changed');
  searchGuard.fail('SearchTimeline', 'schema_changed');
  assert.doesNotThrow(() => searchGuard.check('SearchTimeline'));
  searchGuard.fail('SearchTimeline', 'schema_changed');
  assert.throws(() => searchGuard.check('SearchTimeline'), /schema_changed/);

  guard.fail('TweetDetail', 'session_expired');
  assert.throws(() => guard.check('SearchTimeline'), /session_expired/);
  assert.throws(() => guard.check('TweetDetail'), /session_expired/);
});

test('discovers bounded read-only query IDs without executing bundle or forwarding cookies', async () => {
  const source = '{queryId:"new_search_1234",operationName:"SearchTimeline",operationType:"query",metadata:{featureSwitches:[]}};' +
    '{operationName:"TweetDetail",queryId:"new_detail_1234"};' +
    '{queryId:"create_tweet_123",operationName:"CreateTweet"};';
  assert.deepEqual(extractQueryIds(source), { SearchTimeline: 'new_search_1234', TweetDetail: 'new_detail_1234' });
  assert.throws(() => queryIdOverrides('{"CreateTweet":"create_tweet_123"}'));
  assert.throws(() => queryIdOverrides('{"SearchTimeline":"https://evil"}'));
  const calls = [];
  const result = await discoverQueryIds(async (url, options) => {
    calls.push(url);
    assert.equal(options.headers, undefined);
    assert.equal(options.redirect, 'error');
    return new Response(url === 'https://x.com/home'
      ? '<script src="https://abs.twimg.com/responsive-web/client-web/main.abcdef.js"></script><script src="https://evil/main.js"></script>'
      : source);
  });
  assert.equal(result.SearchTimeline, 'new_search_1234');
  assert.equal(calls.length, 2);
});

function collect(scenario) {
  const dir = mkdtempSync(join(tmpdir(), 'x-collector-'));
  try {
    writeFileSync(join(dir, 'requests.jsonl'), '');
    writeFileSync(join(dir, 'storage_state.json'), JSON.stringify({ cookies: [
      { name: 'auth_token', value: 'FAKE_TOKEN' }, { name: 'ct0', value: 'FAKE_CSRF' },
    ] }));
    writeFileSync(join(dir, '.x-agent-queries.json'), JSON.stringify(['first', 'second', 'third'].map(query => ({ query, product: 'Latest', limit: 20, source: 'keyword' }))));
    const watchlist = scenario === 'detail_schema_then_success'
      ? [{ post_id: '456', last_impressions: 90000 }, { post_id: '789', last_impressions: 120000 }]
      : scenario === 'detail_incomplete_many'
        ? Array.from({length: 8}, (_, i) => ({ post_id: String(456 + i), last_impressions: 90000 + i }))
        : [{ post_id: '456', last_impressions: 90000 }];
    writeFileSync(join(dir, '.x-agent-watchlist.json'), JSON.stringify(watchlist));
    const result = spawnSync(process.execPath, ['--import', fileURLToPath(new URL('./mock-x-transport.mjs', import.meta.url)), fileURLToPath(new URL('../x_collector.mjs', import.meta.url))], {
      cwd: dir, encoding: 'utf8', timeout: 15000,
      env: { ...process.env, TEST_SCENARIO: scenario, SEARCH_CONCURRENCY: '1', DETAIL_CONCURRENCY: '1', SEARCH_SPACING_MIN_MS: '0', SEARCH_SPACING_MAX_MS: '0',
        X_QUERY_ID_DISCOVERY: 'off', X_GRAPHQL_QUERY_IDS: '{}', X_SESSION_STATE_PATH: 'storage_state.json' },
    });
    assert.equal(result.status, 0, result.stderr);
    assert.doesNotMatch(result.stderr, /SENSITIVE_VALUE|FAKE_TOKEN|FAKE_CSRF/);
    return { ...JSON.parse(result.stdout), stderr: result.stderr, requests: readFileSync(join(dir, 'requests.jsonl'), 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) };
  } finally { rmSync(dir, { recursive: true, force: true }); }
}

test('full collector keeps successful search + fresh watchlist metrics', () => {
  const result = collect('success');
  assert.equal(result.health.status, 'success');
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
  assert.equal(result.posts[0].discovery_query_hits, 3);
  assert.equal(result.posts[1].impressions, 50000, 'fresh value replaces watchlist history');
});
test('collector stops asking X once the window is nearly used up, instead of drawing a 429', () => {
  const normal = collect('success').requests.filter(r => r.operation === 'SearchTimeline').length;
  const result = collect('low_remaining');
  const searches = result.requests.filter(r => r.operation === 'SearchTimeline').length;
  assert.ok(searches < normal, `searches ${searches} < ${normal}`);
  assert.match(result.stderr, /stopping: X reports 5 SearchTimeline requests left/);
  assert.equal(result.health.error_code, 'rate_limited');
});
test('media reaches the collector output from both search and watchlist detail', () => {
  const result = collect('media');
  assert.equal(result.health.status, 'success');
  const byId = Object.fromEntries(result.posts.map(p => [p.post_id, p]));
  assert.deepEqual(byId['123'].media.map(m => [m.type, m.url]), [['photo', 'https://pbs.twimg.com/media/SEARCH.jpg']]);
  assert.equal(byId['456'].media[0].type, 'video', 'TweetDetail path carries media too');
  assert.equal(byId['456'].media[0].duration_ms, 8000);
  assert.match(result.stderr, /with_media=2\b/);
  assert.match(collect('success').stderr, /with_media=0\b/, 'text-only posts count as zero, not as a failure');
});
test('SearchTimeline is sent as POST while TweetDetail stays GET', () => {
  const result = collect('search_get_404');
  assert.equal(result.health.status, 'success');
  const search = result.requests.filter(r => r.operation === 'SearchTimeline');
  assert.equal(search.length, 3);
  assert.ok(search.every(r => r.method === 'POST'));
  assert.ok(result.requests.filter(r => r.operation === 'TweetDetail').every(r => r.method === 'GET'));
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
});
test('search probe finds a rotated queryId and keeps it for the cycle', () => {
  const result = collect('search_qid_rotated');
  assert.equal(result.health.status, 'success');
  const search = result.requests.filter(r => r.operation === 'SearchTimeline');
  const accepted = search.findIndex(r => r.queryId === '3fEctOs2-FvTB7_mvm1hrQ' && r.method === 'POST');
  assert.ok(accepted > 0);
  assert.ok(search.slice(accepted).every(r => r.queryId === '3fEctOs2-FvTB7_mvm1hrQ' && r.method === 'POST'));
  assert.equal(search.length - accepted, 3, 'first query is not repeated after a successful probe');
  assert.equal(result.health.search_succeeded, 3);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
});
test('search probe treats error payloads as misses and logs why', () => {
  const result = collect('search_error_payload');
  assert.equal(result.health.status, 'success');
  const search = result.requests.filter(r => r.operation === 'SearchTimeline');
  assert.equal(search.at(-1).queryId, 'gkjsKepM6gl_HmFWoWKfgg');
  assert.equal(result.health.search_succeeded, 3);
  assert.match(result.stderr, /search rejected http=200 codes=0 msg=Query: Unspecified/);
});
test('suspended-account search gate stops search but keeps watchlist details', () => {
  const result = collect('search_suspended');
  assert.equal(result.health.error_code, 'account_restricted');
  assert.equal(result.requests.filter(r => r.operation === 'SearchTimeline').length, 1);
  assert.deepEqual(result.posts.map(p => p.post_id), ['456']);
});
test('search probe is bounded and still reports schema_changed when nothing works', () => {
  const result = collect('search_all_404');
  assert.equal(result.health.error_code, 'schema_changed');
  assert.ok(result.requests.filter(r => r.operation === 'SearchTimeline').length <= 8 + 3);
  assert.deepEqual(result.posts.map(p => p.post_id), ['456'], 'watchlist detail still collected');
});
test('first SearchTimeline schema failure flips the method once', () => {
  const result = collect('search_post_404');
  assert.equal(result.health.status, 'success');
  const methods = result.requests.filter(r => r.operation === 'SearchTimeline').map(r => r.method);
  assert.deepEqual(methods, ['POST', 'GET', 'GET', 'GET']);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
});
test('SDK transaction bootstrap failures select browser fallback without exposing credentials',()=>{
  const result=collect('bootstrap');
  assert.equal(result.health.error_code,'bootstrap_incompatible');
  assert.equal(result.posts.length,0);
});
test('failed detail never emits stale watchlist observation', () => {
  const result = collect('stale');
  assert.deepEqual(result.posts, []);
  assert.equal(result.health.status, 'upstream_error');
});
test('partial success keeps valid data and reports degraded', () => {
  const result = collect('partial');
  assert.equal(result.health.status, 'degraded');
  assert.equal(result.health.error_code, 'rate_limited');
  assert.equal(result.requests.filter(r => r.operation === 'SearchTimeline').length, 2);
  assert.equal(result.posts.length, 2);
});

test('one TweetDetail schema mismatch does not poison later watchlist details', () => {
  const result = collect('detail_schema_then_success');
  assert.equal(result.health.status, 'degraded');
  assert.equal(result.health.error_code, 'schema_changed');
  assert.equal(result.health.detail_succeeded, 1);
  assert.equal(result.health.detail_failed, 1);
  assert.equal(result.health.detail_skipped, 0);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '789']);
  // 456 on the pinned id, 456 again on the published candidate id (the one-per-run probe), then 789.
  assert.equal(result.requests.filter(r => r.operation === 'TweetDetail').length, 3);
});

test('a newly required GraphQL feature is sent as true and costs one extra request in total', () => {
  const result = collect('features_missing');
  assert.equal(result.health.status, 'success', 'self-heal means no failure is recorded');
  assert.ok(result.posts.length > 0);
  assert.match(result.stderr, /\[compat\] SearchTimeline needs features: brand_new_flag \(sent as true\)/);
  const search = result.requests.filter(r => r.operation === 'SearchTimeline');
  assert.equal(search.filter(r => !r.healed).length, 1, 'only the very first request lacks the flag');
  assert.ok(search.length > 1 && search.slice(1).every(r => r.healed), 'every later request carries it from the start');
  // The mock demands the flag on both operations: each is healed exactly once.
  const healLines = result.stderr.split('\n').filter(l => /needs features/.test(l));
  assert.deepEqual(healLines.map(l => l.match(/\] (\w+) needs/)[1]).sort(), ['SearchTimeline', 'TweetDetail'],
    'healed once per operation, not once per request');
});

test('a rotated TweetDetail queryId is found once and does not degrade the run', () => {
  const result = collect('detail_qid_rotated');
  assert.equal(result.health.status, 'success');
  assert.equal(result.health.detail_succeeded, 1);
  assert.equal(result.health.detail_failed, 0);
  assert.match(result.stderr, /\[compat\] TweetDetail accepted queryId=dQDdKtt882nl-Km98FJGSQ/);
  const detail = result.requests.filter(r => r.operation === 'TweetDetail');
  assert.equal(detail.length, 2, 'pinned id miss, then the candidate');
  assert.equal(detail[1].queryId, 'dQDdKtt882nl-Km98FJGSQ');
});

test('one incomplete watchlist detail is skipped without degrading healthy search', () => {
  const result = collect('detail_incomplete');
  assert.equal(result.health.status, 'success');
  assert.equal(result.health.error_code, null);
  assert.equal(result.health.detail_succeeded, 0);
  assert.equal(result.health.detail_failed, 0);
  assert.equal(result.health.detail_skipped, 1);
  assert.equal(result.health.invalid_tweets, 1);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123']);
});

test('many post-local TweetDetail gaps do not degrade a healthy search cycle', () => {
  const result = collect('detail_incomplete_many');
  assert.equal(result.health.status, 'success');
  assert.equal(result.health.error_code, null);
  assert.equal(result.health.search_succeeded, 3);
  assert.equal(result.health.detail_succeeded, 0);
  assert.equal(result.health.detail_failed, 0);
  assert.equal(result.health.detail_skipped, 8);
  assert.equal(result.health.detail_incomplete, 8);
  assert.equal(result.health._detail_skipped_ids.length, 8);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123']);
});

test('one incomplete search page does not poison later search pages', () => {
  const result = collect('search_incomplete_then_success');
  assert.equal(result.health.status, 'success');
  assert.equal(result.health.error_code, null);
  assert.equal(result.health.search_succeeded, 3);
  assert.equal(result.health.search_failed, 0);
  assert.equal(result.health.incomplete_search_pages, 1);
  assert.equal(result.health.invalid_tweets, 1);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
  assert.equal(result.posts[0].discovery_query_hits, 2);
  assert.equal(result.requests.filter(r => r.operation === 'SearchTimeline').length, 3);
});

test('one real search schema mismatch is isolated when later responses recover', () => {
  const result = collect('schema_once_then_success');
  assert.equal(result.health.status, 'degraded');
  assert.equal(result.health.error_code, 'request_failed');
  assert.equal(result.health.search_succeeded, 2);
  assert.equal(result.health.search_failed, 1);
  assert.deepEqual(result.posts.map(p => p.post_id), ['123', '456']);
  assert.equal(result.requests.filter(r => r.operation === 'SearchTimeline').length, 3);
});
for (const [scenario, status] of [['auth', 'session_expired'], ['forbidden', 'access_denied'], ['rate', 'rate_limited'], ['schema', 'schema_changed'], ['missing_views', 'incomplete_observations'], ['network', 'network_error']]) {
  test(`full collector detects ${scenario}`, () => {
    const result = collect(scenario);
    assert.equal(result.health.status, status);
    assert.deepEqual(result.posts, []);
    if (['auth', 'forbidden'].includes(scenario)) assert.equal(result.requests.length, 1);
    if (scenario === 'rate') assert.equal(result.requests.length, 2, 'one search and one detail, no rapid retries');
  });
}

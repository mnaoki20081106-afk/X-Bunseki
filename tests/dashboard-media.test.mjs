import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// Both dashboards are single static HTML files, so the helpers are pulled out of
// the page source and executed as-is. This pins the real shipped code.
const PAGES = ['docs/index.html', 'admin-site/index.html'];

function load(page) {
  const html = readFileSync(fileURLToPath(new URL(`../${page}`, import.meta.url)), 'utf8');
  const start = html.indexOf('function esc(');
  const end = html.indexOf("document.addEventListener('click'", start);
  assert.ok(start > 0 && end > start, `${page}: esc/media helpers present`);
  const api = new Function(`${html.slice(start, end)}; return { esc, mediaSrc, mediaHtml, fmtDur };`)();
  return { html, ...api };
}

const photo = n => ({ type: 'photo', url: `https://pbs.twimg.com/media/IMG${n}.jpg` });

for (const page of PAGES) {
  test(`${page}: esc escapes every HTML-significant character`, () => {
    const { esc } = load(page);
    assert.equal(esc(`<img src=x onerror="a('b')">&`),
      '&lt;img src=x onerror=&quot;a(&#39;b&#39;)&quot;&gt;&amp;');
  });

  test(`${page}: only X's image CDN is rendered, with a size hint`, () => {
    const { mediaSrc } = load(page);
    assert.equal(mediaSrc(photo(1), true), 'https://pbs.twimg.com/media/IMG1?format=jpg&name=medium');
    assert.equal(mediaSrc(photo(1), false), 'https://pbs.twimg.com/media/IMG1?format=jpg&name=small');
    assert.equal(mediaSrc({ url: 'https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg' }, false),
      'https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg');
    for (const bad of ['http://pbs.twimg.com/media/a.jpg', 'https://evil.example/media/a.jpg',
      'https://pbs.twimg.com.evil.example/media/a.jpg', 'javascript:alert(1)', 'data:image/png;base64,AAAA',
      'https://pbs.twimg.com/media/a.jpg"onerror="x', '', null, undefined]) {
      assert.equal(mediaSrc({ url: bad }, false), '', `rejects ${bad}`);
    }
  });

  test(`${page}: media markup cannot be broken out of`, () => {
    const { mediaHtml } = load(page);
    assert.equal(mediaHtml({}), '');
    assert.equal(mediaHtml({ media: [] }), '');
    assert.equal(mediaHtml({ media: [{ type: 'photo', url: 'https://evil.example/a.jpg' }] }), '');
    const html = mediaHtml({
      url: 'https://x.com/i/status/1" onmouseover="alert(1)',
      media: [{ ...photo(1), alt: '"><script>alert(1)</script>' }],
    });
    assert.ok(!/<script/i.test(html), 'no raw <script> from alt text');
    assert.ok(!/"\s+onmouseover=/i.test(html), 'post URL cannot add attributes');
    assert.ok(html.includes('&quot;&gt;&lt;script&gt;'), 'alt text is escaped, not dropped');
  });

  test(`${page}: layout classes, cap and video badge`, () => {
    const { mediaHtml } = load(page);
    assert.match(mediaHtml({ media: [photo(1)] }), /class="pmg n1"/);
    assert.match(mediaHtml({ media: [photo(1)] }), /name=medium/);
    const four = mediaHtml({ media: [1, 2, 3, 4, 5, 6].map(photo) });
    assert.match(four, /class="pmg n4"/);
    assert.equal((four.match(/<img /g) || []).length, 4);
    assert.match(four, /name=small/);
    const video = mediaHtml({ media: [{ type: 'video', url: 'https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/a.jpg', duration_ms: 8000 }] });
    assert.match(video, /<span class="pmb">動画 0:08<\/span>/);
    assert.match(mediaHtml({ media: [{ type: 'animated_gif', url: 'https://pbs.twimg.com/tweet_video_thumb/g.jpg' }] }), />GIF</);
  });

  test(`${page}: sensitive posts start blurred; others are not marked`, () => {
    const { mediaHtml } = load(page);
    const blurred = mediaHtml({ sensitive: true, media: [photo(1), photo(2)] });
    assert.equal((blurred.match(/class="pmi pm-sens"/g) || []).length, 2);
    assert.match(blurred, /センシティブな可能性あり/);
    const clear = mediaHtml({ sensitive: false, media: [photo(1)] });
    assert.ok(!/pm-sens/.test(clear) && !/センシティブ/.test(clear));
    // Anything other than a literal true must not hide or reveal by accident.
    assert.ok(!/pm-sens/.test(mediaHtml({ sensitive: 'false', media: [photo(1)] })));
  });

  test(`${page}: renders the hit card with media after the text`, () => {
    const { html } = load(page);
    assert.ok(html.includes("${esc(p.text||'(文なし/画像など)')}</div>${mediaHtml(p)}"),
      'media is placed directly under the post text');
  });
}

/* Service worker: the app shell must load with no network at all.
 *
 * The rule that matters here is which requests are cacheable and which are not, and
 * getting it backwards is how offline apps show stale data as if it were current:
 *
 *   - The **shell** (html, js, manifest) is cache-first. It changes only on deploy,
 *     and an inspector standing in a canyon needs it to load, not to fail fast.
 *   - `/schema` is network-first with a cache fallback, because the form definition
 *     must be available offline but should update when a deploy changes it.
 *   - **Everything else** — /sync, /pull, /record, /upload — is network-only and is
 *     never cached. Caching a sync response would let the app serve one crew's merged
 *     state to another's tablet, or replay a stale ack and clear an outbox whose ops
 *     never actually reached the server. There is no acceptable stale answer to
 *     "what is the current state of this record", so there is no fallback: the app
 *     works from its own local log when the link is down, which is the whole design.
 *
 * Registered at the root scope on purpose. A service worker served from /static/ can
 * only intercept /static/*, so the shell it was written to cache would not be covered.
 */

const CACHE = 'fieldsync-shell-v1';
const SHELL = ['/', '/app.js', '/manifest.webmanifest'];

// `/schema` is precached at install, not merely cached opportunistically on first use.
// Without it the app shell loads offline and then renders **nothing**: `app.js` cannot
// build a single form control without the field list, so an inspector who opens the app
// with no signal gets an empty page — which defeats the entire purpose of the PWA.
// (Found by reloading with the browser genuinely offline. The app's own "go offline"
// toggle does not catch it, because the schema is already in memory by then.)
const PRECACHE = [...SHELL, '/schema'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;      // never touch POST/PUT — those are sync
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (url.pathname === '/schema') {
    // Network-first with a cache fallback: a deploy may have changed the form, and
    // showing an inspector a field list the backend no longer accepts would silently
    // queue unacceptable ops. But offline it MUST resolve from cache, or the app has no
    // form to render.
    //
    // The cache write is awaited before the response is returned. Firing it off and
    // returning immediately looks equivalent and is not: the worker can be terminated
    // the moment its last response settles, so the `put` frequently never completes and
    // nothing is ever cached — the fallback silently does not exist. Precaching at
    // install covers the first load; this keeps it fresh afterwards.
    event.respondWith(
      fetch(request)
        .then(async (res) => {
          const copy = res.clone();
          const cache = await caches.open(CACHE);
          await cache.put(request, copy);
          return res;
        })
        .catch(() => caches.match(request).then((hit) => hit || Response.error())),
    );
    return;
  }

  if (SHELL.includes(url.pathname)) {
    // `ignoreSearch` matters: the app addresses records by `?record=BR-1042`, so a
    // navigation to `/?record=…` is a *different* cache key from the precached `/` and
    // would miss. Offline, that miss is fatal — the reload fails with ERR_FAILED and the
    // inspector sees the browser's error page instead of the app. Every record URL is the
    // same shell; the query only tells `app.js` which record to project.
    event.respondWith(
      caches.match(request, { ignoreSearch: true }).then((hit) => hit || fetch(request)),
    );
    return;
  }

  // Everything else falls through to the network untouched. Deliberately no
  // fallback: a stale /record or /sync response is worse than an error, because the
  // app would present it as current state.
});

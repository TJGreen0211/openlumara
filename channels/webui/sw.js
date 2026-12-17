const CACHE_NAME = 'openlumara-{{VERSION}}';

// Assets to precache (offline fallback only — while online the fetch handler
// below always goes to the network first)
const ASSETS_TO_CACHE = [
    {{FILE_LIST}},
    '/manifest.json',
    '/icon-192.png',
    '/icon-512.png',
];

console.log('Service Worker loaded: {{VERSION}}');

// fork: only a real copy of the file may be cached. with login on, an expired session
// turns an /ext-assets/ request into a redirect to the login page, which arrives as a
// 200: kept under a versioned url and served cache-first, it would break the module's
// CSS/JS until the next deploy
function cacheable(response) {
  return response.ok && !response.redirected;
}

// ~70 versioned files used to be fetched at once, competing with the page's
// own chat/API requests on a first visit. Small batches still warm the cache
// quickly without starving the visible page.
const PRECACHE_CONCURRENCY = 8;

self.addEventListener('install', (event) => {
  console.log('Installing Service Worker...');
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(async (cache) => {
        console.log(`Caching ${ASSETS_TO_CACHE.length} assets...`);

        for (let i = 0; i < ASSETS_TO_CACHE.length; i += PRECACHE_CONCURRENCY) {
          const batch = ASSETS_TO_CACHE.slice(i, i + PRECACHE_CONCURRENCY);
          await Promise.all(batch.map(async (url) => {
            try {
              const response = await fetch(url);
              if (!cacheable(response)) {
                console.error(`Failed to fetch ${url}: ${response.status}`);
                return;
              }
              await cache.put(url, response);
            } catch (err) {
              console.error(`Error fetching ${url}:`, err.message);
            }
          }));
        }
        console.log('Service Worker installed successfully');
      })
      .catch((err) => {
        console.error('Installation failed:', err);
      })
  );
  // take over as soon as install finishes instead of waiting for the next
  // fresh navigation, so an update lands on the very next page load
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  console.log('Activating Service Worker...');
  event.waitUntil(
    self.clients.claim().then(() => {
      return caches.keys().then((cacheNames) => {
        console.log(`Found ${cacheNames.length} cache(s):`, cacheNames);

        const cachesToDelete = cacheNames.filter((name) => name !== CACHE_NAME);
        console.log(`Deleting ${cachesToDelete.length} old cache(s):`, cachesToDelete);

        return Promise.all(
          cachesToDelete.map((name) => caches.delete(name))
        );
      });
    })
    .then(() => {
      console.log('Service Worker activated');
    })
    .catch((err) => {
      console.error('Activation failed:', err);
    })
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;

  // only handle same-origin GETs; anything else (POSTs, websockets,
  // cross-origin) passes through untouched
  if (request.method !== 'GET' || !request.url.startsWith(self.location.origin)) {
    return;
  }

  // versioned assets (?v=<content hash>) can never go stale: a deploy changes
  // the hash, which is a new url (and a new service worker that drops this
  // cache). serve them cache-first so a page load doesn't wait on ~70 requests
  const url = new URL(request.url);

  // API responses are private, per-user and often change between requests;
  // the service worker has no useful role in serving them.
  if (url.pathname.startsWith('/api/')) { return; }

  if ((url.pathname.startsWith('/assets/') || url.pathname.startsWith('/ext-assets/'))
      && url.searchParams.has('v')) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) return cached;
        return fetch(request).then((response) => {
          if (cacheable(response)) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
          }
          return response;
        });
      })
    );
    return;
  }

  // network-first: always fetch fresh so a deploy's new CSS/JS reaches the
  // client immediately (the old cache-first strategy kept serving the first
  // cached copy — pre-deploy UI — indefinitely, which is how phones got stuck
  // on the old overflowing meeting/voice layout). the precached copy in
  // ASSETS_TO_CACHE remains the offline fallback
  event.respondWith(
    fetch(request)
      .then((response) => {
        // keep a fresh offline copy of asset-like responses; never cache
        // navigations (HTML must always come from the server)
        if (cacheable(response) && (
          request.url.startsWith(self.location.origin + '/assets/') ||
          request.url.includes('/manifest.json') ||
          request.url.includes('/icon-')
        )) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
        }
        return response;
      })
      .catch((err) => {
        // offline: fall back to whatever is cached
        return caches.match(request).then((cached) => cached || Response.error());
      })
  );
});

// fork: Web Push (the webpush module sends them; any module may). The payload is JSON:
// {title, body, tag, chat_id}. A focused tab shows its own toast instead, except on Apple's
// browsers, which take a push that shows nothing as a reason to end the subscription
function appleBrowser() {
  const agent = self.navigator.userAgent || '';
  return /iPhone|iPad|Macintosh/.test(agent) && !/Chrome|Chromium|CriOS|Edg|Firefox|FxiOS/.test(agent);
}

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (err) {
    data = {};
  }
  event.waitUntil((async () => {
    if (!appleBrowser()) {
      const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
      if (windows.some((client) => client.focused && client.visibilityState === 'visible')) return;
    }
    const chatId = typeof data.chat_id === 'string' ? data.chat_id : '';
    await self.registration.showNotification(String(data.title || 'OpenLumara'), {
      body: String(data.body || ''),
      tag: data.tag ? String(data.tag) : undefined,
      icon: '/icon-192.png',
      badge: '/icon-192.png',
      data: { chat_id: chatId },
    });
  })());
});

// opens the notification's chat: in an open tab of this app, or in a new one
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const chatId = event.notification.data?.chat_id || '';
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const tab = windows.find((client) => new URL(client.url).origin === self.location.origin);
    if (tab) {
      await tab.focus();
      tab.postMessage({ type: 'notification-click', chat_id: chatId });
      return;
    }
    const url = new URL('/', self.location.origin);
    if (chatId) url.searchParams.set('open_chat', chatId);
    await self.clients.openWindow(url.href);
  })());
});

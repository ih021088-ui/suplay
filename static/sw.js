/* SU:PLAY 서비스 워커 — 웹 푸시 수신과 알림 클릭 처리만 담당한다 (캐시·오프라인 처리는 하지 않는다) */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', event => {
  let d = {};
  try { d = event.data ? event.data.json() : {}; } catch (e) { d = { body: event.data ? event.data.text() : '' }; }
  // iOS 는 push 마다 반드시 알림을 보여줘야 한다(보여주지 않으면 구독이 취소됨) → 항상 showNotification
  event.waitUntil(self.registration.showNotification(d.title || 'SU:PLAY', {
    body: d.body || '',
    icon: 'static/icons/icon-192.png',
    badge: 'static/icons/badge-96.png',
    tag: d.tag || undefined,        // 같은 tag 는 새 알림이 이전 알림을 대체 (알림창 중복 방지)
    renotify: !!d.tag,
    data: { url: d.url || '#/' },
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  // url 은 '#/post/12' 같은 해시 — 공개 주소 접두어(/<아이디>/)가 붙은 scope 기준으로 절대 주소를 만든다
  const target = new URL((event.notification.data && event.notification.data.url) || '#/', self.registration.scope).href;
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const mine = wins.find(w => w.url.startsWith(self.registration.scope));
    if (mine) {
      await mine.focus();
      mine.postMessage({ type: 'suplay-nav', url: target });   // 열려 있는 앱은 새로고침 없이 해당 모집으로 이동
      return;
    }
    await self.clients.openWindow(target);
  })());
});

// 구독이 브라우저에 의해 갱신/만료되면 페이지가 다시 열릴 때 재등록하도록 알려 준다
self.addEventListener('pushsubscriptionchange', event => {
  event.waitUntil(self.clients.matchAll({ includeUncontrolled: true }).then(cs => cs.forEach(c => c.postMessage({ type: 'suplay-resub' }))));
});

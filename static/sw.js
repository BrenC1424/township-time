'use strict';
// Network-only: do not persist accounts, timesheets, API responses or forms in caches.
self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));
self.addEventListener('fetch',event=>{
 const request=event.request;
 if(request.method!=='GET'||request.mode!=='navigate'||new URL(request.url).origin!==self.location.origin||new URL(request.url).pathname.startsWith('/api/'))return;
 event.respondWith(fetch(request).catch(()=>new Response('<!doctype html><html lang="en"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Township Time - Offline</title><h1>You are offline</h1><p>Reconnect to the internet and reopen Township Time. No clock changes can be saved while offline. Any active shift on the server continues.</p><p><a href="/">Try again</a></p></html>',{status:503,headers:{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store','Content-Security-Policy':"default-src 'none'; base-uri 'none'; frame-ancestors 'none'"}})));
});

// Newest file from the network first; the last saved copy when offline.
const C="market-wire-1",FILES=["./","base.json","live.json","news.json","manifest.webmanifest","icon-192.png"];
self.addEventListener("install",e=>e.waitUntil(caches.open(C).then(c=>c.addAll(FILES)).then(()=>self.skipWaiting())));
self.addEventListener("activate",e=>e.waitUntil(caches.keys().then(k=>Promise.all(k.filter(x=>x.startsWith("market-wire-")&&x!==C).map(x=>caches.delete(x)))).then(()=>self.clients.claim())));
self.addEventListener("fetch",e=>{const u=new URL(e.request.url);if(e.request.method!=="GET"||u.origin!==location.origin)return;
 const key=u.origin+u.pathname;
 e.respondWith((async()=>{const c=await caches.open(C),saved=async()=>{const r=await c.match(key);if(!r)return null;const h=new Headers(r.headers);h.set("x-saved","1");return new Response(await r.blob(),{status:200,headers:h})};
  try{const s=new AbortController(),t=setTimeout(()=>s.abort(),8000),r=await fetch(e.request.mode==="navigate"?u.href:e.request,{signal:s.signal});clearTimeout(t);if(r.ok){await c.put(key,r.clone());return r}return(await saved())||r}
  catch(x){return(await saved())||Response.error()}})())});

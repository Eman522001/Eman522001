const status=document.getElementById("status"),links=document.getElementById("links");
document.getElementById("scan").onclick=async()=>{status.textContent="جارٍ الفحص…";links.textContent="";
const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
try{const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:()=>{
const found=new Set();document.querySelectorAll("video,video source,audio source").forEach(el=>{const u=el.currentSrc||el.src;if(u)found.add(u)});
document.querySelectorAll("a[href]").forEach(a=>{if(/\.(mp4|webm|m3u8|mpd)(\?|$)/i.test(a.href))found.add(a.href)});
return [...found].slice(0,30)}});
if(!result.length){status.textContent="لم تظهر روابط فيديو مباشرة. قد يكون المصدر غير مكشوف أو محمياً.";return}
status.textContent="عُثر على "+result.length+" مصدر/مصادر:";
result.forEach(u=>{const p=document.createElement("p"),a=document.createElement("a");a.href="http://127.0.0.1:8000/?url="+encodeURIComponent(u);a.textContent=u.slice(0,65);a.target="_blank";p.appendChild(a);links.appendChild(p)})}
catch(e){status.textContent="تعذر الفحص: "+e.message}};

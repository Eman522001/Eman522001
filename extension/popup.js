const DEFAULT_APP = "http://127.0.0.1:8000";
const statusEl = document.getElementById("status");
const linksEl = document.getElementById("links");
const appInput = document.getElementById("appUrl");
const scanBtn = document.getElementById("scan");

function setStatus(text) {
  statusEl.textContent = text || "";
}

function normalizeApp(value) {
  let v = (value || "").trim();
  if (!v) return DEFAULT_APP;
  if (!/^https?:\/\//i.test(v)) v = "http://" + v;
  return v.replace(/\/+$/, "");
}

function appUrl() {
  return normalizeApp(appInput.value);
}

function appLink(url) {
  return appUrl() + "/?url=" + encodeURIComponent(url);
}

chrome.storage.local.get({ appUrl: DEFAULT_APP }, (data) => {
  appInput.value = data.appUrl || DEFAULT_APP;
});

document.getElementById("save").addEventListener("click", () => {
  const value = appUrl();
  appInput.value = value;
  chrome.storage.local.set({ appUrl: value }, () => setStatus("حُفظ العنوان: " + value));
});

document.getElementById("open").addEventListener("click", () => {
  chrome.tabs.create({ url: appUrl() + "/" });
});

scanBtn.addEventListener("click", async () => {
  setStatus("جارٍ الفحص…");
  linksEl.textContent = "";
  scanBtn.disabled = true;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.id) throw new Error("لا توجد صفحة مفتوحة.");
    const [{ result } = {}] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => {
        const found = new Set();
        const add = (u) => {
          if (!u) return;
          try {
            const abs = new URL(u, location.href).href;
            if (/^https?:/i.test(abs)) found.add(abs);
          } catch (e) {}
        };
        document.querySelectorAll("video, video source, audio source").forEach((el) => {
          add(el.currentSrc || el.getAttribute("src"));
        });
        document.querySelectorAll("a[href]").forEach((a) => {
          if (/\.(mp4|webm|m3u8|mpd|mov)(\?|#|$)/i.test(a.href)) add(a.href);
        });
        document.querySelectorAll('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]').forEach((m) => {
          add(m.getAttribute("content"));
        });
        return [...found].slice(0, 30);
      }
    });
    const links = Array.isArray(result) ? result : [];
    if (!links.length) {
      setStatus("لم تظهر روابط فيديو مباشرة في هذه الصفحة. قد يكون المصدر غير مكشوف أو مشغّلاً بلا رابط قابل للنسخ. جرّبي نسخ رابط الصفحة نفسها ولصقه في التطبيق.");
      return;
    }
    setStatus("عُثر على " + links.length + " رابط. اختاري واحداً:");
    links.forEach((url) => {
      const item = document.createElement("div");
      item.className = "item";

      const label = document.createElement("div");
      label.className = "url";
      label.textContent = url.length > 90 ? url.slice(0, 90) + "…" : url;

      const row = document.createElement("div");
      row.className = "row";

      const openBtn = document.createElement("button");
      openBtn.className = "small";
      openBtn.textContent = "فتح في التطبيق";
      openBtn.addEventListener("click", () => {
        chrome.tabs.create({ url: appLink(url) });
      });

      const copyBtn = document.createElement("button");
      copyBtn.className = "small";
      copyBtn.textContent = "نسخ الرابط";
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(url);
          setStatus("نُسخ الرابط.");
        } catch (e) {
          setStatus("تعذر النسخ. حدّدي الرابط يدوياً.");
        }
      });

      row.appendChild(openBtn);
      row.appendChild(copyBtn);
      item.appendChild(label);
      item.appendChild(row);
      linksEl.appendChild(item);
    });
  } catch (e) {
    setStatus("تعذر فحص الصفحة: " + (e && e.message ? e.message : String(e)));
  } finally {
    scanBtn.disabled = false;
  }
});

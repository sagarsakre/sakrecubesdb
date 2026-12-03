const detectStatusEl = document.getElementById('detect-status');
const shortcodePillEl = document.getElementById('shortcode-pill');
const urlPreviewEl = document.getElementById('url-preview');
const manualUrlEl = document.getElementById('manual-url');
const addBtnEl = document.getElementById('add-btn');
const feedbackEl = document.getElementById('feedback');
const queueListEl = document.getElementById('queue-list');
const queueCountEl = document.getElementById('queue-count');

let detectedUrl = '';
let detectedShortcode = '';

function extractShortcodeFromUrl(url) {
  const m = (url || '').match(/\/(?:reel|reels|p)\/([A-Za-z0-9_-]+)/);
  return m ? m[1] : '';
}

function normalizeIgUrl(rawUrl) {
  return rawUrl.trim().split('?')[0].replace(/\/+$/, '') + '/';
}

function setFeedback(msg, kind = '') {
  feedbackEl.textContent = msg;
  feedbackEl.className = kind ? `feedback ${kind}` : 'feedback';
}

function renderQueue(jobs) {
  const recent = (jobs || []).slice(0, 6);
  queueCountEl.textContent = jobs ? `${jobs.length} total` : '';
  if (!recent.length) {
    queueListEl.innerHTML = '<div style="color:var(--muted); font-size:12px;">Queue is empty.</div>';
    return;
  }
  queueListEl.innerHTML = recent
    .map((job) => {
      const status = (job.status || 'queued').toLowerCase();
      const title = (job.title || job.shortcode || job.id || 'Instagram').replace(/</g, '&lt;');
      const step = (job.step || status).replace(/</g, '&lt;');
      return `
        <div class="queue-item">
          <div style="min-width:0; flex:1;">
            <div class="queue-item-title">${title}</div>
            <div class="queue-item-step">${step}</div>
          </div>
          <span class="badge ${status}">${status}</span>
        </div>
      `;
    })
    .join('');
}

async function refreshQueue() {
  try {
    const jobs = await fetchCdnJson('data/ingest_queue.json');
    renderQueue(jobs);
    return jobs;
  } catch (err) {
    queueListEl.innerHTML = `<div style="color:var(--red); font-size:12px;">Failed to load queue: ${err.message}</div>`;
    return [];
  }
}

async function checkDuplicateStatus(shortcode) {
  try {
    const [catalog, queue] = await Promise.all([
      fetchCdnJson('data/reels.json').catch(() => []),
      fetchCdnJson('data/ingest_queue.json').catch(() => []),
    ]);

    renderQueue(queue);

    const lower = shortcode.toLowerCase();
    const inLib = (catalog || []).some(
      (r) =>
        (r.shortcode && r.shortcode.toLowerCase() === lower) ||
        (r.id && r.id.toLowerCase().endsWith('-' + lower))
    );
    if (inLib) {
      addBtnEl.disabled = true;
      addBtnEl.textContent = 'Already in Library';
      setFeedback(`This post (${shortcode}) is already in your library.`, 'warn');
      return;
    }

    const activeJob = (queue || []).find(
      (j) =>
        j.shortcode &&
        j.shortcode.toLowerCase() === lower &&
        (j.status === 'queued' || j.status === 'processing')
    );
    if (activeJob) {
      addBtnEl.disabled = true;
      addBtnEl.textContent = `Already ${activeJob.status}`;
      setFeedback(`Already ${activeJob.status} in queue (${shortcode}).`, 'warn');
      return;
    }

    addBtnEl.disabled = false;
    addBtnEl.textContent = 'Add to Library';
    setFeedback('');
  } catch (err) {
    addBtnEl.disabled = false;
    addBtnEl.textContent = 'Add to Library';
  }
}

function applyUrl(rawUrl, fromTab) {
  const sc = extractShortcodeFromUrl(rawUrl);
  if (rawUrl && rawUrl.includes('instagram.com') && sc) {
    detectedUrl = normalizeIgUrl(rawUrl);
    detectedShortcode = sc;
    detectStatusEl.textContent = fromTab ? 'Detected Instagram Post' : 'Ready to Queue';
    shortcodePillEl.textContent = sc;
    shortcodePillEl.style.display = 'inline-block';
    if (fromTab) {
      urlPreviewEl.textContent = detectedUrl;
      urlPreviewEl.style.display = 'block';
      manualUrlEl.style.display = 'none';
    }
    checkDuplicateStatus(sc);
  } else {
    detectedUrl = '';
    detectedShortcode = '';
    detectStatusEl.textContent = 'Open an Instagram Reel or Carousel';
    shortcodePillEl.style.display = 'none';
    urlPreviewEl.style.display = 'none';
    manualUrlEl.style.display = 'block';
    addBtnEl.disabled = true;
    addBtnEl.textContent = 'Add to Library';
    setFeedback('Navigate to an instagram.com/reel/... or /p/... tab, or paste a URL above.');
  }
}

async function submitCurrentUrl() {
  const rawUrl = detectedUrl || manualUrlEl.value.trim();
  const shortcode = extractShortcodeFromUrl(rawUrl);
  if (!rawUrl || !rawUrl.includes('instagram.com') || !shortcode) {
    setFeedback('Please open or paste a valid Instagram Reel, Carousel, or Post URL.', 'err');
    return;
  }

  const cleanUrl = normalizeIgUrl(rawUrl);
  addBtnEl.disabled = true;
  addBtnEl.textContent = 'Checking...';
  setFeedback('');

  try {
    const [catalog, queue] = await Promise.all([
      fetchCdnJson('data/reels.json').catch(() => []),
      fetchCdnJson('data/ingest_queue.json').catch(() => []),
    ]);

    const lower = shortcode.toLowerCase();
    const inLib = (catalog || []).some(
      (r) =>
        (r.shortcode && r.shortcode.toLowerCase() === lower) ||
        (r.id && r.id.toLowerCase().endsWith('-' + lower))
    );
    if (inLib) {
      addBtnEl.textContent = 'Already in Library';
      setFeedback(`Already exists in your library (${shortcode}).`, 'warn');
      return;
    }

    const inQueue = (queue || []).find(
      (j) =>
        j.shortcode &&
        j.shortcode.toLowerCase() === lower &&
        (j.status === 'queued' || j.status === 'processing')
    );
    if (inQueue) {
      addBtnEl.textContent = `Already ${inQueue.status}`;
      setFeedback(`Already in queue (${inQueue.status}) for ${shortcode}.`, 'warn');
      return;
    }

    addBtnEl.textContent = 'Queuing...';
    const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
    const jobId = `portal_${Date.now()}_${shortcode}`;
    const jobDoc = {
      id: jobId,
      url: cleanUrl,
      shortcode,
      title: `Instagram ${shortcode}`,
      source: 'extension',
      target: 'auto',
      status: 'queued',
      step: 'Queued (waiting for worker)',
      progress_pct: 0,
      log_tail: [],
      created_at: nowIso,
      updated_at: nowIso,
    };

    await r2PutJson(`data/queue/jobs/${jobId}.json`, jobDoc);
    const updatedIndex = [jobDoc, ...(queue || []).filter((j) => j.id !== jobId)].slice(0, 50);
    await r2PutJson('data/ingest_queue.json', updatedIndex);

    addBtnEl.classList.add('done');
    addBtnEl.textContent = 'Added to Queue!';
    setFeedback(`Queued ${shortcode} — worker will pick it up shortly.`, 'ok');
    renderQueue(updatedIndex);
  } catch (err) {
    addBtnEl.disabled = false;
    addBtnEl.textContent = 'Add to Library';
    setFeedback(`Failed to queue: ${err.message}`, 'err');
  }
}

addBtnEl.addEventListener('click', submitCurrentUrl);
manualUrlEl.addEventListener('input', () => {
  const val = manualUrlEl.value.trim();
  const sc = extractShortcodeFromUrl(val);
  if (val.includes('instagram.com') && sc) {
    detectedUrl = normalizeIgUrl(val);
    detectedShortcode = sc;
    shortcodePillEl.textContent = sc;
    shortcodePillEl.style.display = 'inline-block';
    checkDuplicateStatus(sc);
  } else {
    detectedUrl = '';
    detectedShortcode = '';
    shortcodePillEl.style.display = 'none';
    addBtnEl.disabled = true;
    addBtnEl.textContent = 'Add to Library';
  }
});

// Initialize on popup open
chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
  const activeTab = tabs && tabs[0];
  const tabUrl = activeTab && activeTab.url ? activeTab.url : '';
  applyUrl(tabUrl, true);
  if (!tabUrl.includes('instagram.com') || !extractShortcodeFromUrl(tabUrl)) {
    refreshQueue();
  }
});

// Poll queue status every 2.5s while popup is open
setInterval(refreshQueue, 2500);

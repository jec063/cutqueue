const sourcesList = document.querySelector('#sources');
const timelineList = document.querySelector('#timeline');
const historyList = document.querySelector('#history');
const jobsList = document.querySelector('#jobs');
const queueStatus = document.querySelector('#queue-status');
const form = document.querySelector('#edit-form');
const controls = document.querySelector('#edit-controls');
const renderButton = document.querySelector('#render');
const cacheButton = document.querySelector('#check-cache');
const cacheStatus = document.querySelector('#cache-check-status');
const resetButton = document.querySelector('#reset');
const importButton = document.querySelector('#import');
const fileInput = document.querySelector('#source-file');
const importStatus = document.querySelector('#import-status');
const status = document.querySelector('#status');
const preview = document.querySelector('#preview');
const results = document.querySelector('#results');
const profileSelect = document.querySelector('#preview-profile');
const previewFormat = document.querySelector('#preview-format');
const downloadPreview = document.querySelector('#download-preview');
const comparisonPanel = document.querySelector('#revision-comparison');
const compareFrom = document.querySelector('#compare-from');
const compareTo = document.querySelector('#compare-to');
const compareStatus = document.querySelector('#compare-status');
const compareResult = document.querySelector('#compare-result');

let demo;
let clips = [];
let revisions = [];
let pending;
let previewUrl;
let previewRevision;
let timelineVersion = 0;
let checkingCache = false;
let cacheUsageVersion = 0;
let latestSubmission;
let monitoring = false;
let jobVersion = 0;
let comparisonVersion = 0;
const jobs = new Map();
const jobRequests = new Set();

function make(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function showStatus(message, error = false) {
  status.textContent = message;
  status.classList.toggle('error', error);
}

function timelineChanged() {
  timelineVersion += 1;
  cacheStatus.textContent = '';
  cacheStatus.classList.remove('error');
  for (const hint of timelineList.querySelectorAll('.cache-hint:not([hidden])')) hint.hidden = true;
  if (!previewUrl) showPreviewFormat(profileSelect.value);
  showStatus(previewUrl ? 'Timeline changed. Queue a preview to see the updated cut.' : '');
}

function makeButton(text, label, action) {
  const button = make('button', '', text);
  button.type = 'button';
  button.setAttribute('aria-label', label);
  button.title = label;
  button.addEventListener('click', action);
  return button;
}

function refreshControls() {
  const busy = Boolean(pending);
  controls.disabled = busy;
  profileSelect.disabled = busy;
  resetButton.disabled = busy;
  renderButton.disabled = busy || clips.length === 0;
  cacheButton.disabled = busy || checkingCache || clips.length === 0;
  renderButton.textContent = pending === 'submit' ? 'Submitting…' : 'Queue preview';
  for (const button of sourcesList.querySelectorAll('button')) {
    button.disabled = busy || clips.length >= demo.maxClips;
  }
  for (const button of historyList.querySelectorAll('button')) {
    button.disabled = busy;
  }
}

function sourceTitle(source) {
  return source.thumbnail ? source.label : `Clip ${source.label}`;
}

function drawSources() {
  const rows = [];
  for (const [filename, source] of Object.entries(demo.sources)) {
    const row = make('li', 'source');
    const swatch = source.thumbnail ? make('img', 'source-swatch') : make('span', 'source-swatch', source.label);
    if (source.thumbnail) {
      swatch.src = source.thumbnail;
      swatch.alt = '';
    } else {
      swatch.style.setProperty('--clip-color', source.color);
      swatch.setAttribute('aria-hidden', 'true');
    }
    const title = sourceTitle(source);
    const details = make('div', 'source-details');
    const name = make('strong', '', title);
    name.title = title;
    details.append(name, make('span', '', `${source.duration.toFixed(2)} s`));
    const add = makeButton('+', `Add ${title}`, () => {
      clips.push({ source: filename, start: 0, end: source.duration });
      drawTimeline();
      timelineChanged();
    });
    row.append(swatch, details, add);
    rows.push(row);
  }
  sourcesList.replaceChildren(...rows);
}

function trimField(clip, property, label, position, duration) {
  const field = make('label', 'trim-field', `${label} (s)`);
  const input = make('input');
  input.type = 'number';
  input.step = 'any';
  input.min = '0';
  input.max = duration;
  input.required = true;
  input.value = clip[property];
  input.setAttribute('aria-label', `${label} seconds for clip ${position}`);
  input.addEventListener('input', () => {
    clip[property] = input.value;
    timelineChanged();
  });
  field.append(input);
  return field;
}

function moveClip(index, offset) {
  const next = index + offset;
  [clips[index], clips[next]] = [clips[next], clips[index]];
  drawTimeline();
  timelineList.children[next].querySelector('h3').focus();
  timelineChanged();
}

function drawTimeline() {
  const entries = clips.map((clip, index) => {
    const source = demo.sources[clip.source];
    const position = index + 1;
    const card = make('li', 'timeline-clip');
    card.style.setProperty('--clip-color', source.color ?? 'var(--accent)');
    const heading = make('h3', '', sourceTitle(source));
    heading.title = sourceTitle(source);
    heading.tabIndex = -1;
    const actions = make('div', 'clip-actions');
    const left = makeButton('←', `Move clip ${position} left`, () => moveClip(index, -1));
    left.disabled = index === 0;
    const right = makeButton('→', `Move clip ${position} right`, () => moveClip(index, 1));
    right.disabled = index + 1 === clips.length;
    const remove = makeButton('×', `Remove clip ${position}`, () => {
      clips.splice(index, 1);
      drawTimeline();
      const nearest = timelineList.children[Math.min(index, clips.length - 1)];
      if (nearest) nearest.querySelector('h3').focus();
      else sourcesList.querySelector('button').focus();
      timelineChanged();
    });
    actions.append(left, right, remove);
    const header = make('div', 'clip-heading');
    header.append(heading, actions);
    const trims = make('div', 'trims');
    trims.append(
      trimField(clip, 'start', 'Start', position, source.duration),
      trimField(clip, 'end', 'End', position, source.duration),
    );
    const hint = make('p', 'cache-hint');
    hint.hidden = true;
    card.append(header, trims, hint);
    return card;
  });
  timelineList.replaceChildren(...entries);
  document.querySelector('#clip-count').textContent = `${clips.length} ${clips.length === 1 ? 'clip' : 'clips'}`;
  document.querySelector('#empty-timeline').hidden = clips.length !== 0;
  refreshControls();
}

function loadTimeline(timeline, profile = demo.defaultProfile) {
  clips = timeline.map(clip => ({ ...clip }));
  profileSelect.value = profile;
  drawTimeline();
  timelineChanged();
}

function resetTimeline() {
  loadTimeline(demo.clips);
}

function drawHistory() {
  const items = revisions.map(revision => {
    const row = make('li');
    const button = makeButton(`Revision ${revision.id}`, `Open revision ${revision.id}`, () => openRevision(revision));
    button.dataset.revision = revision.id;
    if (revision.id === previewRevision) button.setAttribute('aria-current', 'true');
    const order = revision.clips.map(clip => demo.sources[clip.source].label).join(' → ');
    const profile = demo.profiles[revision.profile ?? demo.defaultProfile];
    button.append(make('span', '', `${order} · ${profile.label}`));
    row.append(button);
    return row;
  });
  historyList.replaceChildren(...items);
  document.querySelector('#empty-history').hidden = items.length > 0;
  refreshComparisonChoices();
  refreshControls();
}

function refreshComparisonChoices() {
  comparisonPanel.hidden = revisions.length < 2;
  if (comparisonPanel.hidden) return;
  for (const [select, fallback] of [[compareFrom, revisions[1]], [compareTo, revisions[0]]]) {
    const previous = select.value;
    select.replaceChildren(...revisions.map(revision => {
      const profile = demo.profiles[revision.profile ?? demo.defaultProfile];
      const option = make('option', '', `Revision ${revision.id} · ${profile.label}`);
      option.value = revision.id;
      return option;
    }));
    select.value = revisions.some(revision => String(revision.id) === previous) ? previous : fallback.id;
  }
}

function clearComparison() {
  comparisonVersion += 1;
  compareResult.hidden = true;
  compareStatus.classList.remove('error');
  compareStatus.textContent = '';
}

function showComparison(comparison) {
  const summary = Object.entries(comparison.counts).filter(([, count]) => count)
    .map(([kind, count]) => `${count} ${kind}`);
  const frames = comparison.matching_frames;
  summary.push(`${frames} ${frames === 1 ? 'frame matches' : 'frames match'} source, trim, and profile`);
  compareStatus.textContent = summary.join(' · ');

  const profiles = document.querySelector('#compare-profiles');
  profiles.hidden = comparison.before_profile === comparison.after_profile;
  if (!profiles.hidden) {
    const before = demo.profiles[comparison.before_profile].label;
    const after = demo.profiles[comparison.after_profile].label;
    profiles.textContent = `Preview quality changed from ${before} to ${after}.`;
  }

  const labels = { unchanged: 'Unchanged', moved: 'Moved', retrimmed: 'Trim changed', added: 'Added', removed: 'Removed' };
  const placement = clip => clip ? `${clip.position} · ${clip.start}–${clip.end} s` : '—';
  const rows = comparison.rows.map(({ kind, before, after }) => {
    const source = (after ?? before).source;
    const name = demo.sources[source] ? sourceTitle(demo.sources[source]) : source;
    const row = make('tr');
    const title = make('th', '', name);
    title.scope = 'row';
    row.append(title, make('td', '', labels[kind]), make('td', '', placement(before)), make('td', '', placement(after)));
    return row;
  });
  document.querySelector('#compare-rows').replaceChildren(...rows);
  compareResult.hidden = false;
}

for (const select of [compareFrom, compareTo]) select.addEventListener('change', clearComparison);
document.querySelector('#compare-form').addEventListener('submit', async event => {
  event.preventDefault();
  clearComparison();
  const version = comparisonVersion;
  compareStatus.textContent = 'Comparing saved cuts…';
  try {
    const query = new URLSearchParams({ from: compareFrom.value, to: compareTo.value });
    const response = await fetch(`/api/revision-diff?${query}`);
    const comparison = await response.json();
    if (version !== comparisonVersion) return;
    if (!response.ok) throw new Error(comparison.error);
    showComparison(comparison);
  } catch (error) {
    if (version !== comparisonVersion) return;
    compareStatus.classList.add('error');
    compareStatus.textContent = error.message || 'Could not compare these revisions.';
  }
});

function showDiagnostics(diagnostics) {
  document.querySelector('#diagnostics').hidden = !diagnostics;
  if (!diagnostics) return;
  const total = diagnostics.reused_frames + diagnostics.encoded_frames;
  document.querySelector('#frames-reused').textContent = `${diagnostics.reused_frames} of ${total} frames reused`;
  document.querySelector('#frames-encoded').textContent = `${diagnostics.encoded_frames} frames encoded`;
  const progress = document.querySelector('#reuse-progress');
  progress.max = total;
  progress.value = diagnostics.reused_frames;
  document.querySelector('#normalize-time').textContent = `${diagnostics.normalize_ms.toFixed(1)} ms`;
  document.querySelector('#assemble-time').textContent = `${diagnostics.assemble_ms.toFixed(1)} ms`;
  document.querySelector('#render-time').textContent = `${diagnostics.total_ms.toFixed(1)} ms`;
}

function showPreviewFormat(profileName) {
  const profile = demo.profiles[profileName];
  previewFormat.textContent = `${profile.width} × ${profile.height} · ${demo.fps} fps`;
}

function showPreview(blob, revision) {
  const nextUrl = URL.createObjectURL(blob);
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = nextUrl;
  preview.src = previewUrl;
  const profile = revision.profile ?? demo.defaultProfile;
  showPreviewFormat(profile);
  downloadPreview.href = previewUrl;
  downloadPreview.download = `cutqueue-revision-${revision.id}-${profile}.mp4`;
  preview.hidden = false;
  document.querySelector('#placeholder').hidden = true;
  document.querySelector('#reused').textContent = revision.reused;
  document.querySelector('#encoded').textContent = revision.encoded;
  document.querySelector('#preview-duration').textContent = '';
  results.hidden = false;
  showDiagnostics(revision.diagnostics);
  previewRevision = revision.id;
  for (const button of historyList.querySelectorAll('button')) {
    button.setAttribute('aria-current', Number(button.dataset.revision) === revision.id ? 'true' : 'false');
  }
}

async function previewBlob(revisionId) {
  const response = await fetch(`/api/revisions/${revisionId}/preview.mp4`);
  if (!response.ok) throw new Error('Could not load the saved preview.');
  return response.blob();
}

async function openRevision(revision) {
  latestSubmission = undefined;
  pending = 'open';
  refreshControls();
  showStatus(`Opening revision ${revision.id}…`);
  try {
    const blob = await previewBlob(revision.id);
    loadTimeline(revision.clips, revision.profile);
    showPreview(blob, revision);
    showStatus(`Opened revision ${revision.id}. The cache counts are from its original render.`);
  } catch {
    showStatus(`Could not open revision ${revision.id}.`, true);
  } finally {
    pending = undefined;
    refreshControls();
  }
}

function applyJobs(updated) {
  let changed = false;
  for (const job of updated) {
    if (jobs.get(job.id)?.status !== job.status) changed = true;
    jobs.set(job.id, job);
  }
  if (!changed) return;

  const focused = document.activeElement.closest('#jobs [data-job-id]')?.dataset.jobId;
  const allJobs = [...jobs.values()];
  const retried = new Set(allJobs.map(job => job.retry_of));
  const rows = allJobs.sort((a, b) => b.id - a.id).map(job => {
    const messages = {
      queued: 'Queued',
      running: 'Rendering',
      cancelling: 'Stopping after the current step…',
      cancelled: 'Canceled',
      succeeded: `Saved as revision ${job.revision_id}`,
      failed: job.error,
    };
    const row = make('li', 'job');
    row.dataset.jobId = job.id;
    row.tabIndex = -1;
    row.append(make('strong', '', `Job ${job.id}`), make('span', job.status === 'failed' ? 'error' : '', messages[job.status]));
    if (job.retry_of) row.append(make('span', '', `Retry of job ${job.retry_of}`));
    if (job.status === 'queued' || job.status === 'running') {
      row.append(jobButton(job, 'cancel', 'Cancel'));
    } else if ((job.status === 'failed' || job.status === 'cancelled') && !retried.has(job.id)) {
      row.append(jobButton(job, 'retry', 'Retry'));
    }
    return row;
  });
  jobsList.replaceChildren(...rows);
  document.querySelector('#empty-queue').hidden = rows.length > 0;
  const row = rows.find(item => item.dataset.jobId === focused);
  if (row) (row.querySelector('button') ?? row).focus({ preventScroll: true });
  return true;
}

function jobButton(job, action, label) {
  const button = makeButton(label, `${label} job ${job.id}`, () => controlJob(job.id, action));
  if (jobRequests.has(job.id)) button.setAttribute('aria-disabled', 'true');
  return button;
}

async function controlJob(id, action) {
  if (jobRequests.has(id)) return;
  jobRequests.add(id);
  const findButton = () => jobsList.querySelector(`[data-job-id="${id}"] button`);
  findButton()?.setAttribute('aria-disabled', 'true');
  queueStatus.textContent = '';
  queueStatus.classList.remove('error');
  try {
    const response = await fetch(`/api/jobs/${id}/${action}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
    });
    const job = await response.json();
    if (!response.ok) throw new Error(job.error);
    jobVersion += 1;
    applyJobs([job]);
    if (action === 'retry') queueStatus.textContent = `Job ${job.id} is the retry of job ${id}.`;
    monitorJobs();
  } catch (error) {
    queueStatus.classList.add('error');
    queueStatus.textContent = error.message || 'Could not update the render job.';
  } finally {
    jobRequests.delete(id);
    findButton()?.removeAttribute('aria-disabled');
  }
}

async function getJSON(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error();
  return response.json();
}

function formatBytes(bytes) {
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${bytes} B`;
}

async function refreshCacheUsage() {
  const usage = document.querySelector('#cache-usage');
  const requestedVersion = ++cacheUsageVersion;
  let text;
  try {
    const { segments, bytes, budget_bytes: budget } = await getJSON('/api/cache');
    const limit = budget === null ? '' : ` / ${formatBytes(budget)}`;
    text = `Cache · ${segments} ${segments === 1 ? 'segment' : 'segments'} · ${formatBytes(bytes)}${limit}`;
  } catch {
    text = 'Cache usage unavailable';
  }
  if (requestedVersion !== cacheUsageVersion) return;
  usage.textContent = text;
  usage.hidden = false;
}

async function loadMissingSources(saved) {
  if (!saved.some(revision => revision.clips.some(clip => !demo.sources[clip.source]))) return;
  const updated = await getJSON('/api/demo');
  demo.sources = { ...demo.sources, ...updated.sources };
  drawSources();
  refreshControls();
}

importButton.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', async () => {
  const [file] = fileInput.files;
  if (!file) return;
  importButton.disabled = true;
  importStatus.classList.remove('error');
  importStatus.textContent = `Importing ${file.name}…`;
  try {
    const query = new URLSearchParams({ name: file.name });
    const response = await fetch(`/api/sources?${query}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: file,
    });
    const imported = await response.json();
    if (!response.ok) throw new Error(imported.error);
    demo.sources[imported.source] = imported.details;
    drawSources();
    refreshControls();
    importStatus.textContent = response.status === 201
      ? `Added ${imported.details.label} to source clips.`
      : `${imported.details.label} is already in this project.`;
  } catch (error) {
    importStatus.classList.add('error');
    importStatus.textContent = error.message || 'Could not import the video.';
  } finally {
    fileInput.value = '';
    importButton.disabled = false;
  }
});

function hasActiveJobs() {
  return [...jobs.values()].some(job => ['queued', 'running', 'cancelling'].includes(job.status));
}

function hasNewRevisions() {
  const latestRevision = revisions[0]?.id ?? 0;
  return [...jobs.values()].some(job => job.revision_id > latestRevision);
}

async function showCompletedSubmission() {
  const submission = latestSubmission;
  if (!submission || pending) return;
  const job = jobs.get(submission.id);
  if (job.status === 'failed') {
    latestSubmission = undefined;
    showStatus(`Job ${job.id}: ${job.error}`, true);
  } else if (job.status === 'cancelled') {
    latestSubmission = undefined;
    showStatus(`Job ${job.id} canceled.`);
  } else if (job.status === 'succeeded') {
    const revision = revisions.find(item => item.id === job.revision_id);
    try {
      const blob = await previewBlob(revision.id);
      if (latestSubmission !== submission || pending) return;
      latestSubmission = undefined;
      showPreview(blob, revision);
      const changed = timelineVersion !== submission.timelineVersion;
      showStatus(`Saved revision ${revision.id}.${changed ? ' The timeline has newer edits.' : ''}`);
    } catch (error) {
      if (latestSubmission !== submission || pending) return;
      latestSubmission = undefined;
      showStatus(`Saved revision ${revision.id}. ${error.message}`, true);
    }
  }
}

async function monitorJobs() {
  if (monitoring) return;
  monitoring = true;
  try {
    while (latestSubmission || hasActiveJobs() || hasNewRevisions()) {
      await new Promise(resolve => setTimeout(resolve, 300));
      try {
        const version = jobVersion;
        const updated = await getJSON('/api/jobs');
        if (version === jobVersion && applyJobs(updated)) await refreshCacheUsage();
        if (hasNewRevisions()) {
          const saved = await getJSON('/api/revisions');
          await loadMissingSources(saved);
          revisions = saved;
          drawHistory();
        }
        await showCompletedSubmission();
      } catch {
        if (!pending) showStatus('Could not refresh the render queue. Retrying…', true);
      }
    }
  } finally {
    monitoring = false;
  }
}

async function checkCache(edit) {
  if (checkingCache) return;
  const checkedVersion = timelineVersion;
  checkingCache = true;
  refreshControls();
  cacheStatus.classList.remove('error');
  cacheStatus.textContent = 'Checking the segment cache…';
  for (const hint of timelineList.querySelectorAll('.cache-hint:not([hidden])')) hint.hidden = true;
  try {
    const response = await fetch('/api/render-plan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(edit),
    });
    const plan = await response.json();
    if (checkedVersion !== timelineVersion) return;
    if (!response.ok) throw new Error(plan.error);
    const labels = { cached: 'Cached', encode: 'Will encode', reuse_in_render: 'Reuse from earlier clip' };
    const hints = timelineList.querySelectorAll('.cache-hint');
    plan.segments.forEach(({ status, frames }, index) => {
      const hint = hints[index];
      hint.textContent = `${labels[status]} · ${frames} ${frames === 1 ? 'frame' : 'frames'}`;
      hint.dataset.cacheState = status;
      hint.hidden = false;
    });
    cacheStatus.textContent = `Estimate · ${plan.reused} reused (${plan.reused_frames} frames) · ${plan.encoded} to encode (${plan.encoded_frames} frames)`;
  } catch (error) {
    if (checkedVersion !== timelineVersion) return;
    cacheStatus.classList.add('error');
    cacheStatus.textContent = error.message || 'Could not check the cache.';
  } finally {
    checkingCache = false;
    refreshControls();
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (pending || clips.length === 0) return;
  const edit = {
    profile: profileSelect.value,
    clips: clips.map(clip => ({ ...clip, start: Number(clip.start), end: Number(clip.end) })),
  };
  if (event.submitter === cacheButton) {
    await checkCache(edit);
    return;
  }
  const submittedVersion = timelineVersion;
  pending = 'submit';
  refreshControls();
  showStatus('Submitting render job…');
  try {
    const response = await fetch('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(edit),
    });
    const job = await response.json();
    if (!response.ok) throw new Error(job.error);
    latestSubmission = { id: job.id, timelineVersion: submittedVersion };
    if (!jobs.has(job.id)) applyJobs([job]);
    showStatus(`Job ${job.id} queued.`);
    monitorJobs();
  } catch (error) {
    showStatus(error.message || 'Could not queue the preview.', true);
  } finally {
    pending = undefined;
    refreshControls();
  }
});

preview.addEventListener('loadedmetadata', () => {
  document.querySelector('#preview-duration').textContent = `${preview.duration.toFixed(2)} s`;
});
preview.addEventListener('error', () => showStatus('This browser could not play the MP4 preview.', true));
resetButton.addEventListener('click', resetTimeline);
profileSelect.addEventListener('change', timelineChanged);

async function loadDemo() {
  try {
    const [initialDemo, initialRevisions, initialJobs] = await Promise.all([
      getJSON('/api/demo'), getJSON('/api/revisions'), getJSON('/api/jobs'),
    ]);
    demo = initialDemo;
    revisions = initialRevisions;
    profileSelect.replaceChildren(...Object.entries(demo.profiles).map(([name, profile]) => {
      const option = make('option', '', `${profile.label} (${profile.width} × ${profile.height})`);
      option.value = name;
      return option;
    }));
    drawSources();
    resetTimeline();
    await loadMissingSources(revisions);
    drawHistory();
    applyJobs(initialJobs);
    importButton.disabled = false;
    await refreshCacheUsage();
    if (revisions.length > 0) await openRevision(revisions[0]);
    monitorJobs();
  } catch {
    showStatus('Could not load the project. Check the editor server log.', true);
  }
}

loadDemo();

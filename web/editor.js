const sourcesList = document.querySelector('#sources');
const timelineList = document.querySelector('#timeline');
const form = document.querySelector('#edit-form');
const controls = document.querySelector('#edit-controls');
const renderButton = document.querySelector('#render');
const resetButton = document.querySelector('#reset');
const status = document.querySelector('#status');
const preview = document.querySelector('#preview');
const results = document.querySelector('#results');

let demo;
let clips = [];
let busy = false;
let previewUrl;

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
  showStatus(previewUrl ? 'Timeline changed. Render again to update the preview.' : '');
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
  controls.disabled = busy;
  resetButton.disabled = busy;
  renderButton.disabled = busy || clips.length === 0;
  renderButton.textContent = busy ? 'Rendering…' : 'Render preview';
  for (const button of sourcesList.querySelectorAll('button')) {
    button.disabled = busy || clips.length >= demo.maxClips;
  }
}

function drawSources() {
  for (const [filename, source] of Object.entries(demo.sources)) {
    const row = make('li', 'source');
    const swatch = make('span', 'source-swatch', source.label);
    swatch.style.setProperty('--clip-color', source.color);
    swatch.setAttribute('aria-hidden', 'true');
    const details = make('div', 'source-details');
    details.append(make('strong', '', `Clip ${source.label}`), make('span', '', `${source.duration.toFixed(2)} s`));
    const add = makeButton('+', `Add clip ${source.label}`, () => {
      clips.push({ source: filename, start: 0, end: source.duration });
      drawTimeline();
      timelineChanged();
    });
    row.append(swatch, details, add);
    sourcesList.append(row);
  }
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
    card.style.setProperty('--clip-color', source.color);
    const heading = make('h3', '', `Clip ${source.label}`);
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
    card.append(header, trims);
    return card;
  });
  timelineList.replaceChildren(...entries);
  document.querySelector('#clip-count').textContent = `${clips.length} ${clips.length === 1 ? 'clip' : 'clips'}`;
  document.querySelector('#empty-timeline').hidden = clips.length !== 0;
  refreshControls();
}

function resetTimeline() {
  clips = demo.clips.map(clip => ({ ...clip }));
  drawTimeline();
  timelineChanged();
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (busy || clips.length === 0) return;
  const edit = { clips: clips.map(clip => ({ ...clip, start: Number(clip.start), end: Number(clip.end) })) };
  busy = true;
  refreshControls();
  showStatus('Rendering preview…');
  try {
    const response = await fetch('/api/render', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(edit),
    });
    if (!response.ok) throw new Error((await response.json()).error);
    const nextUrl = URL.createObjectURL(await response.blob());
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = nextUrl;
    preview.src = previewUrl;
    preview.hidden = false;
    document.querySelector('#placeholder').hidden = true;
    document.querySelector('#reused').textContent = response.headers.get('X-CutQueue-Reused');
    document.querySelector('#encoded').textContent = response.headers.get('X-CutQueue-Encoded');
    document.querySelector('#preview-duration').textContent = '';
    results.hidden = false;
    showStatus('');
  } catch (error) {
    showStatus(error.message || 'Could not render the preview.', true);
  } finally {
    busy = false;
    refreshControls();
  }
});

preview.addEventListener('loadedmetadata', () => {
  document.querySelector('#preview-duration').textContent = `${preview.duration.toFixed(2)} s`;
});
preview.addEventListener('error', () => showStatus('This browser could not play the MP4 preview.', true));
resetButton.addEventListener('click', resetTimeline);

async function loadDemo() {
  try {
    const response = await fetch('/api/demo');
    if (!response.ok) throw new Error();
    demo = await response.json();
    drawSources();
    resetTimeline();
  } catch {
    showStatus('Could not load the demo. Check that the editor server is running.', true);
  }
}

loadDemo();

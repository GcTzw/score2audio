'use strict';
const $ = x => document.getElementById(x);
const data = JSON.parse($('payload').textContent);
const entries = data.entries;
let current = 0;
const patches = new Map();
$('score-name').textContent = data.title + ' · ' + data.count + ' 小節';
$('binding').textContent = data.geometry;
$('issue-count').textContent = entries.length;
const buttons = entries.map((e, i) => {
  const b = document.createElement('button');
  b.type = 'button'; b.className = 'pick';
  const n = document.createElement('span');
  n.className = 'pick-num'; n.textContent = String(i + 1).padStart(2, '0');
  const body = document.createElement('span'), t = document.createElement('span'), sub = document.createElement('span');
  t.className = 'pick-title'; t.textContent = e.label;
  sub.className = 'pick-note'; sub.textContent = e.navNote; body.append(t, sub);
  b.append(n, body); b.addEventListener('click', () => switchTo(i)); $('issues').append(b);
  return b;
});
function showImage(id, value) {
  const img = $(id + '-img');
  if (value) img.src = value;
  else img.removeAttribute('src');
  img.hidden = !value;
  $(id + '-empty').hidden = Boolean(value);
}
function switchTo(i) {
  if (i < 0 || i >= entries.length) return;
  current = i;
  const item = entries[i];
  $('ordinal').textContent = '疑點 ' + (i + 1) + ' / ' + entries.length;
  $('issue-label').textContent = item.label;
  $('detail').textContent = item.detail;
  $('left-note').textContent = item.sourceNote;
  $('right-note').textContent = item.targetNote;
  showImage('left', item.source);
  showImage('right', item.target);
  $('prev').disabled = i === 0;
  $('next').disabled = i === entries.length - 1;
  $('zoom').disabled = !item.source && !item.target;
  buttons.forEach((b, j) => b.setAttribute('aria-current', i === j ? 'true' : 'false'));
  renderEditor();
}
$('prev').addEventListener('click', () => switchTo(current - 1));
$('next').addEventListener('click', () => switchTo(current + 1));
$('zoom').addEventListener('click', () => {
  const e = entries[current], grid = $('zoom-panes');
  grid.replaceChildren();
  for (const [value, caption] of [[e.source,e.sourceNote],[e.target,e.targetNote]]) {
    if (!value) continue;
    const f = document.createElement('figure'), t = document.createElement('figcaption'), im = document.createElement('img');
    t.textContent = caption; im.src = value; im.alt = caption;
    f.append(t, im); grid.append(f);
  }
  $('large').showModal();
});
$('close').addEventListener('click', () => $('large').close());
window.addEventListener('keydown', e => {
  if ($('large').open || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault();
    switchTo(current + (e.key === 'ArrowRight' ? 1 : -1));
  }
});
if (entries.length) switchTo(0);
else {
  $('workspace').hidden = true;
  $('empty').hidden = false;
}

function updateTray() {
  const list = $('patchList');
  list.replaceChildren();
  for (const change of [...patches.values()].sort((a,b)=>a.ordinal-b.ordinal)) {
    const line = document.createElement('li');
    line.textContent = '第 '+change.ordinal+' 小節 · '+change.label+' · ♩＝'+change.bpm;
    list.append(line);
  }
  $('patchTray').hidden = patches.size === 0;
}
function renderEditor() {
  const item = entries[current]?.tempo;
  const panel = $('editor');
  panel.hidden = !item;
  if (!item) return;
  $('tempoChange').textContent = '辨識結果沒有速度記號 → 原譜候選：♩＝'+item.bpm+'。還需要你確認起拍位置。';
  const select = $('onset');
  select.replaceChildren(new Option('請先核對原譜，再選位置',''));
  const selected = patches.get(item.ordinal);
  item.offsets.forEach((o,i) => {
    const pick = new Option(o.label, String(i));
    if (selected && selected.numerator === o.numerator && selected.denominator === o.denominator) pick.selected=true;
    select.append(pick);
  });
  $('undoPatch').hidden = !selected;
  $('stagePatch').disabled = select.value === '';
}
$('onset').addEventListener('change', () => { $('stagePatch').disabled = $('onset').value === ''; });
$('stagePatch').addEventListener('click', () => {
  const item = entries[current]?.tempo, index = $('onset').value;
  if (!item || index === '') return;
  const offset = item.offsets[Number(index)];
  if (!offset) return;
  patches.set(item.ordinal,{...offset,ordinal:item.ordinal,bpm:item.bpm});
  updateTray(); renderEditor();
});
$('undoPatch').addEventListener('click', () => {
  const item = entries[current]?.tempo;
  if (item) patches.delete(item.ordinal);
  updateTray(); renderEditor();
});
$('exportPatch').addEventListener('click', () => {
  if (!data.patchBinding || !patches.size) return;
  const operations = [...patches.values()].sort((a,b)=>a.ordinal-b.ordinal).map(p=>({
    ordinal:p.ordinal,quarterBpm:p.bpm,offsetNumerator:p.numerator,offsetDenominator:p.denominator
  }));
  const url = URL.createObjectURL(new Blob([JSON.stringify({...data.patchBinding,operations},null,2)],{type:'application/json'}));
  const a = document.createElement('a');
  a.href=url; a.download='score-tempo-patch.json';
  document.body.append(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(url),5000);
});
